import functools
import re
import secrets
import tempfile
import time
from datetime import datetime
from pathlib import Path

import aiohttp
import interactions as ipy
from pymongo import ReturnDocument
from pymongo.errors import PyMongoError
import validators
from beanie import PydanticObjectId
from interactions import utils

from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.config.emojis import (
    ERROR_EMOJI,
    IMPORTANT_EMOJI,
    SUCCESS_EMOJI,
)
from elo_bot.config.game import (
    DISTRICT_CHOICES,
    DISTRICT_INDEX,
)
from elo_bot.config.ids import (
    COMMAND_CHANNEL,
    ELO_BLACKLIST_ROLE,
    LVL1_ROLES,
    LVL2_ROLES,
    LVL3_ROLES,
)
from elo_bot.config.presentation import (
    FOOTER_TEXT,
    ORDINAL_REPRESENTATIONS,
    UNAVAILABLE_IMAGE,
)
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout, BaseLink, EloFinal, Match, OverrideCode, Participant
from elo_bot.discord.interactions import payload_roles
from elo_bot.discord.mentions import mention_user
from elo_bot.extensions.match.groups import base_group
from elo_bot.core.finals import FINAL_DISTRICTS, FinalError, is_final_match
from elo_bot.core.links import format_base_link
from elo_bot.features.base_submission.parsing import parse_base_district
from elo_bot.features.finals.scout_images import request_scout_views, store_scout_image
from elo_bot.features.finals.scout_ui import scout_forward_text, scout_opening_text, scout_panel
from elo_bot.features.finals.scouting import FINAL_BASES_LOCKED, scheduled_scout_opens_at, scout_opens_at
from elo_bot.features.matches.attack_bases import assign_bases
from elo_bot.features.matches.base_assignment import assign_for_attackers, assignment_receipt, may_view_assignment
from elo_bot.features.matches.base_history import HelperBaseHandoff
from elo_bot.features.matches.messages import (
    match_message_embeds,
)
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.matches.thread_messages import (
    find_match_thread_announcement,
)
from elo_bot.core.match_results import is_match_finished
from elo_bot.integrations.files import discard_file
from elo_bot.integrations.http import download_file
from elo_bot.features.matches.controls import check_current_match, is_non_player_staff, update_match
from elo_bot.features.matches.timing import hosting_started


class MatchBaseCommands:
    @staticmethod
    async def _is_helper_base(base: BaseLink) -> bool:
        return bool(base.base_quality or await BaseLayout.find_one(
            {"$or": [{"link": base.link}, {"previous_links": base.link}]}, BaseLayout.quality != "Private",
        ))

    @staticmethod
    async def _save_match_bases(ctx, match: Match, player: int, previous: dict[int, str | None]) -> bool:
        if not previous:
            return True
        participant = match.participants[player]
        query = {"_id": match.id, f"participants.{player}.user_id": participant.user_id,
                 "final_districts": match.final_districts}
        changes = {}
        for index, link in previous.items():
            path = f"participants.{player}.bases.{index}"
            query[f"{path}.link"] = link if link is not None else {"$exists": False}
            base = participant.bases[index]
            changes[path] = base.model_dump() if base else None
        update = {"$set": changes}
        if is_final_match(match):
            query["final_base_page_revision"] = match.final_base_page_revision
            update["$inc"] = {"final_base_page_revision": 1}
        if not await update_match(match, query, update):
            await ctx.send(f"{ERROR_EMOJI} The match changed. Your bases were not saved.", ephemeral=True)
            return False
        return True

    @staticmethod
    async def _remove_match_bases(match: Match, player: int, removed: dict[int, str]) -> bool:
        """Clear the side's bases in `removed` (district index -> the link read there) only while each still holds
        that link and the side is unstored and not started on.

        A stored-base reservation, a start or a new base that commits first wins: this write then matches nothing.
        Only districts that held a base are written, so a base submitted meanwhile for an empty district stays.
        """
        opponent = 1 - player
        # A legacy row without `is_war` loads as a war, so a war condition also matches the missing field.
        query = {"_id": match.id, "is_war": {"$ne": False} if match.is_war else False,
                 f"participants.{player}.user_id": match.participants[player].user_id,
                 # Not `None`: Mongo also reads this path as each participant's missing field "1", so a null
                 # condition always matches. A negative condition must hold on every path.
                 f"participants.{opponent}.base_store": {"$not": {"$type": "object"}},
                 f"participants.{opponent}.opponent_bases_stored": {"$ne": True}}
        for side in (opponent,) if match.is_war else (0, 1):
            query.update({f"times.{side}": match.times[side], f"hosts.{side}": match.hosts[side],
                          f"host_clans.{side}": match.host_clans[side]})
        field = f"participants.{player}.bases"
        # Each cleared district must still hold the base that was read, which also means the list exists, so the
        # dotted index never creates an object.
        query.update({f"{field}.{index}.link": link for index, link in removed.items()})
        update = {"$set": {f"{field}.{index}": None for index in removed}}
        if is_final_match(match):
            if MatchBaseCommands._final_bases_locked(match, opponent):
                return False
            query["final_base_page_revision"] = match.final_base_page_revision
            query[f"scheduled_times.{opponent}"] = match.scheduled_times[opponent]
            query[f"final_started_times.{opponent}"] = None
            update["$inc"] = {"final_base_page_revision": 1}
        return await update_match(match, query, update)

    @staticmethod
    async def _reply_base_submission_requested(ctx: ipy.ComponentContext, both_confirmed: bool) -> None:
        if both_confirmed:
            # Both players confirmed; the districts are set when the thread opens.
            await ctx.send(f"{IMPORTANT_EMOJI} The match thread is being opened. "
                           f"We will let the helpers know that you wish to submit bases!", ephemeral=True)
        else:
            await ctx.send(
                f"{ERROR_EMOJI} Must wait for your opponent to confirm districts first. "
                f"However, we will let the helpers know that you wish to submit bases!",
                ephemeral=True
            )

    @ipy.component_callback(re.compile(r"^submit_bases\|\w+$"))
    async def submit_bases_button(self, ctx: ipy.ComponentContext):
        if ctx.channel and int(ctx.channel.id) == COMMAND_CHANNEL and not ctx.message.contains_mention(ctx.author):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        parts = ctx.custom_id.split("|")
        token = parts[1]
        match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.edit_origin(components=utils.misc_utils.disable_components(*ctx.message.components))
            await ctx.send(f"{ERROR_EMOJI} It seems that this match has been cancelled.", ephemeral=True)
            return

        if not match.base_submission:
            await ctx.send(f"{ERROR_EMOJI} Base submission is not enabled for this match.", ephemeral=True)
            return

        # figure out which side the author is on
        author_id = str(ctx.author.id)
        if not match.participants or len(match.participants) < 2:
            await ctx.send(f"{ERROR_EMOJI} Invalid match data.", ephemeral=True)
            return

        if is_final_match(match):
            # Final threads no longer post this button; older thread messages may still carry it.
            await ctx.send(f"{ERROR_EMOJI} Submit your bases with `/match base submit` in this thread.", ephemeral=True)
            return

        # A public fallback message can mention other users, so match the caller against the stored players.
        participant_ids = [participant.user_id for participant in match.participants[:2]]
        if author_id not in participant_ids:
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        player_index = participant_ids.index(author_id)
        opp_index = 1 - player_index

        # 10-minute cutoff:
        # - non-war: shared scheduled time (we store in times[0]/times[1])
        # - war:     opponent's scheduled time at their index
        now = int(datetime.now().timestamp())
        times = match.times

        # pick the "non-war" scheduled time (either side; earlier code sets both equal)
        non_war_ts = times[0]
        war_ts = times[opp_index]

        too_late = (
                (not match.is_war and non_war_ts is not None and (non_war_ts - now) < 600) or
                (match.is_war and war_ts is not None and (war_ts - now) < 600)
        )
        if too_late:
            await ctx.edit_origin(components=utils.misc_utils.disable_components(*ctx.message.components))
            await ctx.send(
                f"{ERROR_EMOJI} It is too late to submit now, you can only submit bases 10 minutes before the match.",
                ephemeral=True
            )
            return

        # require opponent to confirm districts first
        # (in this model, final_districts must be fully set)
        if not all(match.final_districts):
            # The request counts only while the thread is unopened: confirm_match reads it after binding.
            requested = await match.get_pymongo_collection().find_one_and_update(
                {"_id": match.id, "thread": None}, {"$set": {f"participants.{player_index}.submit_bases": True}},
                return_document=ReturnDocument.AFTER)
            if requested is not None:
                # The stored match, not the earlier read, says whether an acceptance has committed meanwhile.
                await self._reply_base_submission_requested(
                    ctx, all(participant.get("confirmed") for participant in requested["participants"]))
                return
            match = await Match.find_one(Match.token == token)
            if match is None:
                await ctx.send(f"{ERROR_EMOJI} It seems that this match has been cancelled.", ephemeral=True)
                return

        participant = match.participants[player_index]
        modal = ipy.Modal(title="Base Submission", custom_id=f"submit_bases_modal|{token}")
        for i, district in enumerate(match.final_districts):
            base_data = participant.bases[i]
            if base_data and await self._is_helper_base(base_data):
                continue
            modal.add_components(
                ipy.ParagraphText(
                    label=district,
                    value=(base_data.link if base_data else None),
                    placeholder="Put the base link here and make sure it is not expired",
                    max_length=200,
                    custom_id=district,
                    required=False
                )
            )

        if not modal.components:
            await ctx.send(
                f"{ERROR_EMOJI} All your bases are helper bases, so there are no bases you can submit here.",
                ephemeral=True,
            )
            return

        await ctx.send_modal(modal)

    @ipy.modal_callback(re.compile(r"^submit_bases_modal\|\w+$"))
    async def submit_bases_modal(self, ctx: ipy.ModalContext, **response):
        await ctx.defer(ephemeral=True)

        parts = ctx.custom_id.split("|")
        token = parts[1]

        # load match and base data
        match: Match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.send(f"{ERROR_EMOJI} Match not found or cancelled.", ephemeral=True)
            return

        if is_final_match(match):
            await ctx.send(f"{ERROR_EMOJI} Use `/match base submit match:{match.final_node_id} base_link:<link>` for each base.",
                           ephemeral=True)
            return

        author_id = str(ctx.author.id)
        participant = next((p for p in match.participants if p.user_id == author_id), None)
        if not participant:
            await ctx.send(f"{ERROR_EMOJI} You are not part of this match.", ephemeral=True)
            return

        previous = {}
        for index, expected_district in enumerate(match.final_districts):
            if expected_district not in response:
                continue
            base_link = response[expected_district]
            recorded_base = participant.bases[index]
            if (recorded_base.link if recorded_base else "") == base_link:
                continue
            if recorded_base and await self._is_helper_base(recorded_base):
                await ctx.send(f"{ERROR_EMOJI} A Helper base was assigned for **{expected_district}**. "
                               "Reopen the submission form.", ephemeral=True)
                return
            previous[index] = recorded_base.link if recorded_base else None
            if not base_link:
                participant.bases[index] = None
                continue

            # validation checks
            if not validators.url(base_link):
                await ctx.send(f"{ERROR_EMOJI} Invalid URL for the {ORDINAL_REPRESENTATIONS[index]} base.",
                               ephemeral=True)
                return

            district = parse_base_district(base_link)
            if district is None:
                await ctx.send(f"{ERROR_EMOJI} The {ORDINAL_REPRESENTATIONS[index]} base link does not look like "
                               f"a Clash of Clans link.", ephemeral=True)
                return

            if district != expected_district:
                await ctx.send(f"{ERROR_EMOJI} Expected district for the {ORDINAL_REPRESENTATIONS[index]} base is "
                               f"**{expected_district}**, but your link is for **{district}**.", ephemeral=True)
                return

            helper_base = await BaseLayout.find_one(
                BaseLayout.link == base_link,
                BaseLayout.quality != "Private",
            )
            if helper_base:
                await ctx.send(
                    f"{ERROR_EMOJI} The submitted base for **{expected_district}** is a helper's base. "
                    f"You may still use it, but please generate a different link.",
                    ephemeral=True,
                )
                return

            # save base
            participant.bases[index] = BaseLink(link=base_link, image=UNAVAILABLE_IMAGE)

        if not await self._save_match_bases(ctx, match, match.participants.index(participant), previous):
            return

        async with match_message_lock(match.thread):
            # update pinned match embed
            thread = await self.bot.fetch_channel(match.thread)
            match_msg = await find_match_thread_announcement(thread, match, self.bot.user.id)
            if match_msg is None:
                await ctx.send(
                    f"{ERROR_EMOJI} Your bases were saved, but the match message could not be updated. "
                    "Please ask a host to notify the helpers.",
                    ephemeral=True,
                )
                return
            if not match_msg.pinned:
                await match_msg.pin()

            embed = match_msg.embeds[0]
            note = f"- {mention_user(ctx.author)} has submitted bases."
            if len(embed.fields) < 5:
                embed.add_field(name="**Notes**", value=note)
            elif not re.search(
                    rf"(?:<@!?{ctx.author.id}>|users/{ctx.author.id}(?:\?tab=wishlist)?>\)(?:\*\*)?) has submitted bases\.",
                    embed.fields[4].value,
            ):
                embed.fields[4].value += f"\n{note}"

            await edit_channel_message(match_msg, embeds=match_message_embeds(match_msg.embeds))

        await ctx.send(f"{SUCCESS_EMOJI} Your bases are submitted!", components=[], ephemeral=True)

    @ipy.Task.create(ipy.IntervalTrigger(minutes=10))
    async def base_notify(self):
        matches: list[Match] = await Match.find_all().to_list()
        ts = int(datetime.now().timestamp())

        for match in matches:
            token = match.token

            if match.is_war:
                # per-player times
                for player in range(2):
                    if match.times and player < len(match.times):
                        t = match.times[player]
                    else:
                        t = None

                    if t and (t - 600 - ts) < 600:
                        opponent = 0 if player else 1
                        date = datetime.fromtimestamp(t - 600)
                        task = ipy.Task(
                            functools.partial(assign_bases, self.bot, token, player, opponent),
                            ipy.DateTrigger(date)
                        )
                        task.start()

    @base_group.subcommand(sub_cmd_name="remove", sub_cmd_description="Remove one or all of a player's bases")
    @ipy.slash_option(
        name="player",
        description="The player whose bases to remove; leave blank for your own",
        opt_type=ipy.OptionType.USER,
        required=False
    )
    @ipy.slash_option(
        name="district",
        description="The district to remove; leave blank to remove all",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES,
        required=False
    )
    @ipy.slash_option(
        name="override_code",
        description="An override code for privileged removal",
        opt_type=ipy.OptionType.STRING,
        min_length=16,
        max_length=16,
        required=False
    )
    async def match_base_remove(self, ctx: ipy.SlashContext, player: ipy.User | None = None,
                                district: str | None = None, override_code: str | None = None):
        await ctx.defer(ephemeral=True)

        match: Match | None = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True
            )
            return

        if not await check_current_match(ctx, match):
            return
        author_id = str(ctx.author.id)
        participant_ids = [p.user_id for p in match.participants[:2]]
        is_owner = author_id == str(self.bot.owner.id)
        is_player = author_id in participant_ids
        if not (is_player or is_owner or any(ctx.author.has_role(role) for role in LVL2_ROLES)):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to run this command!", ephemeral=True)
            return
        if player is None and not is_player:
            await ctx.send(f"{ERROR_EMOJI} Select the player whose bases to remove.", ephemeral=True)
            return
        target_id = str(player.id) if player else author_id
        if target_id not in participant_ids:
            await ctx.send(f"{ERROR_EMOJI} {player.mention} is not a player in this match.", ephemeral=True)
            return
        # An override code relaxes timing, never ownership: a player only ever removes their own bases.
        if is_player and target_id != author_id and not is_owner:
            await ctx.send(f"{ERROR_EMOJI} You can only remove your own bases.", ephemeral=True)
            return

        p_idx = participant_ids.index(target_id)
        o_idx = 1 - p_idx
        p: Participant = match.participants[p_idx]  # the player whose bases will be removed
        o: Participant = match.participants[o_idx]  # opponent, who attacks these bases

        if is_final_match(match) and self._final_bases_locked(match, o_idx):
            await ctx.send(f"{ERROR_EMOJI} {FINAL_BASES_LOCKED}", ephemeral=True)
            return
        if is_final_match(match) and match.final_started_times[o_idx] is not None:
            await ctx.send(f"{ERROR_EMOJI} You cannot remove bases after the match has started.", ephemeral=True)
            return
        if hosting_started(match, o_idx) if match.is_war else hosting_started(match):
            await ctx.send(f"{ERROR_EMOJI} You cannot remove bases after the match has started.", ephemeral=True)
            return
        # The opponent's stored-base slot holds these bases; removing them would strand that reservation.
        if o.base_store is not None or o.opponent_bases_stored:
            await ctx.send(f"{ERROR_EMOJI} <@{p.user_id}>'s bases are stored for this match. Use **Undo** on the "
                           "stored-base message before removing them.", ephemeral=True)
            return

        has_override = await OverrideCode.is_valid("match", override_code)
        district_index = None
        if district is None:
            finished = is_match_finished(match, player=o_idx)
        else:
            if district not in (match.final_districts or []):
                await ctx.send(f"{ERROR_EMOJI} **{district}** is not one of the assigned districts!", ephemeral=True)
                return
            district_index = (match.final_districts.index(district) if is_final_match(match)
                              else DISTRICT_INDEX[district])
            finished = match.is_autowin is True or bool(o.result and len(o.result) > district_index
                                                         and o.result[district_index])
        if finished and not has_override:
            await ctx.send(f"{ERROR_EMOJI} You cannot remove a base once the match has been finished.", ephemeral=True)
            return

        if district_index is not None and not (p.bases and len(p.bases) > district_index and p.bases[district_index]):
            await ctx.send(f"{ERROR_EMOJI} <@{p.user_id}> does not have any bases for `{district}`.", ephemeral=True)
            return

        # Only districts holding a base are cleared, each only while it still holds that base.
        indices = range(min(len(p.bases), len(match.final_districts))) if district_index is None else [district_index]
        removed = {i: p.bases[i].link for i in indices if match.final_districts[i] and p.bases[i]}
        if not removed:
            await ctx.send(f"{ERROR_EMOJI} <@{p.user_id}> does not have any bases.", ephemeral=True)
            return
        if has_override and not await OverrideCode.consume("match", override_code):
            await ctx.send(
                f"{ERROR_EMOJI} The override code has expired or was already used.",
                ephemeral=True,
            )
            return

        for i in removed:
            p.bases[i] = None
        if not await self._remove_match_bases(match, p_idx, removed):
            await ctx.send(f"{ERROR_EMOJI} The match changed, so no base was removed. Check the match and try again.",
                           ephemeral=True)
            return

        if district_index is None:
            await ctx.send(f"{SUCCESS_EMOJI} You have successfully removed all bases submitted by <@{p.user_id}>!",
                           ephemeral=True)
        else:
            await ctx.send(f"{SUCCESS_EMOJI} You have successfully removed <@{p.user_id}>'s base for **{district}**",
                           ephemeral=True)

    @base_group.subcommand(sub_cmd_name="assign", sub_cmd_description="Fill empty match slots with Helper bases")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="attacker", description="Who will attack these bases (default both players)",
        opt_type=ipy.OptionType.INTEGER,
        choices=[ipy.SlashCommandChoice(name="Player 1", value=0),
                 ipy.SlashCommandChoice(name="Player 2", value=1),
                 ipy.SlashCommandChoice(name="Both", value=2)],
    )
    async def match_base_assign(self, ctx: ipy.SlashContext, attacker: int = 2):
        await ctx.defer(ephemeral=True)
        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match or len(match.participants) != 2 or attacker not in (0, 1, 2):
            await ctx.send(f"{ERROR_EMOJI} Use this command in a 1v1 match thread.", ephemeral=True)
            return
        if not is_non_player_staff(match, ctx.author):
            await ctx.send(f"{ERROR_EMOJI} Only staff outside this match can assign bases.", ephemeral=True)
            return
        if not await check_current_match(ctx, match):
            return
        sides = (0, 1) if attacker == 2 else (attacker,)
        names = {}
        for side in sides:
            member = await ctx.guild.fetch_member(match.participants[side].user_id)
            names[side] = member.display_name if member else f"Player {side + 1}"
        try:
            result = await assign_for_attackers(match, sides, ctx.channel.created_at.timestamp())
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        except PyMongoError:
            await ctx.send(f"{ERROR_EMOJI} Could not verify the assignment. Run `/match base assign` again.",
                           ephemeral=True)
            return
        if is_final_match(result.match):
            for side in sides:
                if result.added(side):
                    request_scout_views(self.bot, result.match.id, 1 - side)
        await ctx.send(**assignment_receipt(result, names, str(ctx.author.id), str(self.bot.owner.id)))

    @ipy.component_callback(re.compile(r"^assigned_bases\|\d+\|[a-f0-9]{24}\|[01]$"))
    async def assigned_bases_button(self, ctx: ipy.ComponentContext):
        await ctx.defer(ephemeral=True)
        _, actor, match_id, side = ctx.custom_id.split("|")
        if actor != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        match = await Match.get(PydanticObjectId(match_id))
        attacker = int(side)
        roles = payload_roles(ctx)
        if (not match or match.thread != str(ctx.channel.id) or len(match.participants) != 2
                or (roles is not None and roles.isdisjoint(LVL2_ROLES))
                or not is_non_player_staff(match, ctx.author)
                or not may_view_assignment(match, attacker, actor, str(self.bot.owner.id))):
            await ctx.send(f"{ERROR_EMOJI} These bases are no longer available to you.", ephemeral=True)
            return
        if not await check_current_match(ctx, match):
            return
        if is_final_match(match):
            opens = scout_opens_at(match, attacker)
            if opens is None or time.time() < opens:
                await ctx.send(f"{ERROR_EMOJI} Scouting is not open for this player.", ephemeral=True)
                return
        await self._send_match_bases(ctx, match, 1 - attacker)

    @base_group.subcommand(sub_cmd_name="set", sub_cmd_description="Set bases for the match")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player to set bases for",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1)
        ],
        required=True
    )
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    @ipy.slash_option(
        name="base_ss",
        description="Screenshot of your first base",
        opt_type=ipy.OptionType.ATTACHMENT,
        required=False
    )
    async def match_base_set(self, ctx: ipy.SlashContext, player: int, base_link: str, base_ss: ipy.Attachment = None):
        await ctx.defer(ephemeral=True)

        # validate link
        if not validators.url(base_link):
            await ctx.send(f"{ERROR_EMOJI} The link you have provided is invalid.", ephemeral=True)
            return

        district = parse_base_district(base_link)
        if district is None:
            await ctx.send(
                f"{ERROR_EMOJI} The link you have provided does not look like a Clash of Clans base link.",
                ephemeral=True
            )
            return

        match: Match | None = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True
            )
            return

        if not await check_current_match(ctx, match):
            return
        # disallow hosts command if the invoker is a player; they must use "match base submit"
        if any(str(ctx.author.id) == p.user_id for p in match.participants[:2]):
            await ctx.send(
                f"{ERROR_EMOJI} You cannot use the command as one of the players. Please use "
                f"{self.bot.mention_command(name='match base submit', scope=int(ctx.guild.id))} instead.",
                ephemeral=True
            )
            return

        # only a host or bot owner can set bases
        host_ids = [h for h in (match.hosts or []) if h]
        if (str(ctx.author.id) not in host_ids) and (str(ctx.author.id) != str(self.bot.owner.id)):
            await ctx.send(f"{ERROR_EMOJI} Only the host is allowed to set bases.", ephemeral=True)
            return

        # for non-war matches, ensure a time is scheduled
        if (not match.is_war) and not match.matched_time:
            await ctx.send(f"{ERROR_EMOJI} Please schedule a time for the match first.", ephemeral=True)
            return

        # ensure the link's district is part of this match
        if district not in (match.final_districts or []):
            await ctx.send(
                f"{ERROR_EMOJI} **{district}** is not chosen for this match, you cannot submit a base for it.",
                ephemeral=True
            )
            return

        # resolve participant and district index
        p_idx = 0 if player == 0 else 1
        p: Participant = match.participants[p_idx]
        d_idx = match.final_districts.index(district) if is_final_match(match) else DISTRICT_INDEX[district]

        finished_player = 1 - p_idx if match.is_war else None
        if is_match_finished(match, player=finished_player):
            await ctx.send(f"{ERROR_EMOJI} The match has already finished.", ephemeral=True)
            return

        # prevent overwriting an existing base
        if p.bases and len(p.bases) > d_idx and p.bases[d_idx]:
            await ctx.send(
                f"{ERROR_EMOJI} A base has already been set for `{district}`. If you wish to set another one, "
                f"please remove the existing one using `/match base remove`.",
                ephemeral=True
            )
            return

        # handle optional screenshot upload
        base_image_url = UNAVAILABLE_IMAGE
        if base_ss:
            token = secrets.token_hex(8)
            downloaded = await download_file(base_ss.url, f"temp/{token}.webp")
            if not downloaded:
                await ctx.send(f"{ERROR_EMOJI} Something went wrong when downloading the image.", ephemeral=True)
                return

            try:
                file_msg = await self.bot.owner.send(file=ipy.File(f"temp/{token}.webp"), silent=True)
            finally:
                await discard_file(f"temp/{token}.webp")
            base_image_url = file_msg.attachments[0].url

        # write into the document and persist
        p.bases[d_idx] = BaseLink(link=base_link, image=base_image_url)
        if not await self._save_match_bases(ctx, match, p_idx, {d_idx: None}):
            return

        await ctx.send(
            f"{SUCCESS_EMOJI} You have set <@{p.user_id}>'s base for **{district}**",
            ephemeral=True
        )

    @base_group.subcommand(sub_cmd_name="submit", sub_cmd_description="Submit bases for your match")
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    @ipy.slash_option(
        name="base_ss",
        description="Screenshot of your first base",
        opt_type=ipy.OptionType.ATTACHMENT,
        required=False
    )
    async def match_base_submit(self, ctx: ipy.SlashContext, base_link: str, base_ss: ipy.Attachment = None):
        await ctx.defer(ephemeral=True)

        # validate link
        if not validators.url(base_link):
            await ctx.send(f"{ERROR_EMOJI} The link you have provided is invalid.", ephemeral=True)
            return

        district = parse_base_district(base_link)
        if district is None:
            await ctx.send(
                f"{ERROR_EMOJI} The link you have provided does not look like a Clash of Clans base link.",
                ephemeral=True
            )
            return

        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True
            )
            return
        if not await check_current_match(ctx, match):
            return

        if not match.base_submission:
            await ctx.send(f"{ERROR_EMOJI} Base submission is not enabled for this match.", ephemeral=True)
            return

        if is_final_match(match) and base_ss:
            await ctx.send(f"{ERROR_EMOJI} Final bases get their image from Helper. Submit the link without a "
                           "screenshot.", ephemeral=True)
            return

        participant_ids = [p.user_id for p in match.participants]
        author_id = str(ctx.author.id)

        if is_final_match(match) and (ctx.guild_id != match.routing_guild_id
                or ctx.author.has_role(ELO_BLACKLIST_ROLE) or match.final_superseded or match.final_result_id):
            await ctx.send(f"{ERROR_EMOJI} This match is unavailable or finished.", ephemeral=True)
            return

        if author_id not in participant_ids:
            await ctx.send(
                f"{ERROR_EMOJI} Only the players participating the match can submit bases. "
                f"Please ask a host to use `/match base set` if you need help.",
                ephemeral=True
            )
            return

        # determine opponent index
        if author_id == participant_ids[0]:
            opp_index = 1
            author_index = 0
        else:
            opp_index = 0
            author_index = 1

        finished_player = opp_index if match.is_war else None
        if is_match_finished(match, player=finished_player):
            await ctx.send(f"{ERROR_EMOJI} The match has already finished.", ephemeral=True)
            return

        # Final bases lock at scouting or start, whichever comes first.
        now_ts = int(datetime.now().timestamp())
        if is_final_match(match):
            if match.final_started_times[opp_index] is not None:
                await ctx.send(f"{ERROR_EMOJI} Your bases are locked because your opponent has started.", ephemeral=True)
                return
            if self._final_bases_locked(match, opp_index):
                await ctx.send(f"{ERROR_EMOJI} {FINAL_BASES_LOCKED}", ephemeral=True)
                return
        else:
            match_time = None
            if match.times:
                match_time = match.times[opp_index] if match.is_war else match.times[0]
            if match_time and (match_time - now_ts) < 600:
                await ctx.send(
                    f"{ERROR_EMOJI} It is too late to submit now, you can only submit bases 10 minutes before the match.",
                    ephemeral=True
                )
                return

        # the link's district must be one of the assigned districts
        if district not in (match.final_districts or []):
            await ctx.send(
                f"{ERROR_EMOJI} The link is for **{district}**, which is not chosen for this match.",
                ephemeral=True
            )
            return

        d_idx = match.final_districts.index(district) if is_final_match(match) else DISTRICT_INDEX[district]

        # disallow helper bases
        is_helper_base = await BaseLayout.find_one(BaseLayout.link == base_link, BaseLayout.quality != "Private")
        if is_helper_base:
            await ctx.send(
                f"{ERROR_EMOJI} The link is a helper's base. You may still use this base, but please "
                f"generate a different link for it.",
                ephemeral=True
            )
            return

        # prevent duplicate submission for this district
        author_participant = match.participants[author_index]
        previous_base = author_participant.bases[d_idx]
        if is_final_match(match) and previous_base and await self._is_helper_base(previous_base):
            await ctx.send(f"{ERROR_EMOJI} The **{district}** base is a Helper base and cannot be replaced.", ephemeral=True)
            return
        if not is_final_match(match) and author_participant.bases and len(author_participant.bases) > d_idx and author_participant.bases[d_idx]:
            await ctx.send(
                f"{ERROR_EMOJI} A base has already been submitted for `{district}`. If you wish to submit another one, "
                f"please remove the existing one using `/match base remove`.",
                ephemeral=True
            )
            return

        # optional screenshot upload
        base_image_url = UNAVAILABLE_IMAGE
        if base_ss:
            token = secrets.token_hex(8)
            downloaded = await download_file(base_ss.url, f"temp/{token}.webp")
            if not downloaded:
                await ctx.send(f"{ERROR_EMOJI} Something went wrong when downloading the image.", ephemeral=True)
                return

            try:
                file_msg = await self.bot.owner.send(file=ipy.File(f"temp/{token}.webp"), silent=True)
            finally:
                await discard_file(f"temp/{token}.webp")
            base_image_url = file_msg.attachments[0].url

        # persist on the document (no list-size enforcing per your note)
        if is_final_match(match):
            scout_image = await store_scout_image(self.bot, base_link, author_id, ctx=ctx)
            if scout_image is None:
                return
            # The Helper capture takes a while; scouting may have opened meanwhile.
            if self._final_bases_locked(match, opp_index):
                await ctx.send(f"{ERROR_EMOJI} {FINAL_BASES_LOCKED}", ephemeral=True)
                return
            author_participant.bases[d_idx] = BaseLink(link=base_link, image=scout_image, scout_view=True)
        else:
            author_participant.bases[d_idx] = BaseLink(link=base_link, image=base_image_url)
        if is_final_match(match):
            saved = await update_match(match, {
                "_id": match.id, "final_base_page_revision": match.final_base_page_revision,
                "final_superseded": False, "final_result_id": None,
                f"participants.{author_index}.user_id": author_id,
                f"final_started_times.{opp_index}": None,
                "times": match.times,
            }, {"$set": {f"participants.{author_index}.bases.{d_idx}": author_participant.bases[d_idx].model_dump()},
                "$inc": {"final_base_page_revision": 1}})
            if not saved:
                await ctx.send(f"{ERROR_EMOJI} The match changed. Your base was not saved.", ephemeral=True)
                return
        elif not await self._save_match_bases(ctx, match, author_index, {d_idx: None}):
            return

        async with match_message_lock(ctx.channel.id):
            # edit the pinned match message to inform helpers (unchanged behavior)
            try:
                match_msg = await find_match_thread_announcement(ctx.channel, match, self.bot.user.id)
            except ipy.errors.HTTPException:
                await ctx.send(f"{ERROR_EMOJI} Base saved. The match message could not be updated; notify the host.",
                               ephemeral=True)
                return
            if match_msg is None:
                await ctx.send(
                    f"{ERROR_EMOJI} Your base was saved, but the match message could not be updated. "
                    "Please ask a host to notify the helpers.",
                    ephemeral=True,
                )
                return
            try:
                if not match_msg.pinned:
                    await match_msg.pin()
                note = f"- {mention_user(ctx.author)} has submitted bases."
                if len(match_msg.embeds[0].fields) < 5:
                    match_msg.embeds[0].add_field(name="**Notes**", value=note)
                elif not re.search(
                        rf"(?:<@!?{ctx.author.id}>|users/{ctx.author.id}(?:\?tab=wishlist)?>\)(?:\*\*)?) has submitted bases\.",
                        match_msg.embeds[0].fields[4].value,
                ):
                    match_msg.embeds[0].fields[4].value += f"\n{note}"
                await edit_channel_message(match_msg, embeds=match_message_embeds(match_msg.embeds))
            except ipy.errors.HTTPException:
                await ctx.send(f"{ERROR_EMOJI} Base saved. The match message could not be updated; notify the host.",
                               ephemeral=True)
                return

        await ctx.send(
            f"{SUCCESS_EMOJI} Base submitted for **{district}**.",
            ephemeral=True
        )

    @staticmethod
    def _final_bases_locked(match: Match, attacker: int) -> bool:
        opens = scheduled_scout_opens_at(match, attacker)
        return opens is not None and time.time() >= opens

    @staticmethod
    def _scout_attackers(ctx: ipy.InteractionContext, match: Match) -> tuple[int, ...]:
        player = next((side for side, participant in enumerate(match.participants)
                       if participant.user_id == str(ctx.author.id)), None)
        if any(ctx.author.has_role(role) for role in LVL1_ROLES):
            return (1, 0) if player == 1 else (0, 1)
        return () if player is None else (player,)

    @base_group.subcommand(sub_cmd_name="scout", sub_cmd_description="Scout your opponent's bases before a Final match")
    async def match_base_scout(self, ctx: ipy.SlashContext):
        await ctx.defer(ephemeral=True)
        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match or not is_final_match(match) or match.final_superseded:
            await ctx.send(f"{ERROR_EMOJI} Use this command in an Elo Final match thread.", ephemeral=True)
            return
        attackers = self._scout_attackers(ctx, match)
        if not attackers:
            await ctx.send(f"{ERROR_EMOJI} Only the players and managers can scout this match.", ephemeral=True)
            return
        openings = {side: at for side in attackers if (at := scout_opens_at(match, side)) is not None}
        now = time.time()
        attacker = next((side for side, at in openings.items() if now >= at), None)
        if attacker is None:
            paused = any(side in match.final_scouting_paused_sides for side in attackers)
            message = scout_opening_text(min(openings.values(), default=None), paused=paused)
            await ctx.send(f"{ERROR_EMOJI} {message}", ephemeral=True)
            return
        embed, controls = scout_panel(match, str(ctx.author.id), attacker, 0, manager=len(attackers) == 2)
        await ctx.send(embed=embed, components=controls, ephemeral=True)

    @ipy.component_callback(re.compile(r"^finalscout\|\d+\|[a-f0-9]{24}\|(district|view)$"))
    async def final_scout_select(self, ctx: ipy.ComponentContext):
        await self._show_scout_page(ctx, ctx.values[0] if len(ctx.values) == 1 else "")

    @ipy.component_callback(re.compile(r"^finalscout\|\d+\|[a-f0-9]{24}\|page\|[01]\|[0-6]$"))
    async def final_scout_page(self, ctx: ipy.ComponentContext):
        await self._show_scout_page(ctx, ctx.custom_id.split("|", 4)[4])

    async def _show_scout_page(self, ctx: ipy.ComponentContext, page: str):
        """Show one attacker's view of one district; ``page`` is ``attacker|district``."""
        _, owner, match_id, *_ = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        if not re.fullmatch(r"[01]\|[0-6]", page):
            await ctx.send(f"{ERROR_EMOJI} This page no longer exists.", ephemeral=True)
            return
        attacker, district = map(int, page.split("|"))
        await ctx.defer(edit_origin=True)
        match = await Match.get(match_id)
        if not match or match.thread != str(ctx.channel.id) or not is_final_match(match) or match.final_superseded:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} The paginated message is no longer available.",
                                  embeds=[], components=[])
            return
        attackers = self._scout_attackers(ctx, match)
        if attacker not in attackers:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                                  embeds=[], components=[])
            return
        embed, controls = scout_panel(match, owner, attacker, district, manager=len(attackers) == 2)
        await ctx.edit_origin(embed=embed, components=controls)

    @ipy.component_callback(re.compile(r"^finalscout\|\d+\|[a-f0-9]{24}\|forward\|[01]$"))
    async def final_scout_forward(self, ctx: ipy.ComponentContext):
        """DM every scout image of the viewed side, so the attacker can keep them at hand."""
        _, owner, match_id, _, side = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)
        attacker = int(side)
        match = await Match.get(match_id)
        if not match or match.thread != str(ctx.channel.id) or not is_final_match(match) or match.final_superseded:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return
        if attacker not in self._scout_attackers(ctx, match):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!", ephemeral=True)
            return
        opens = scout_opens_at(match, attacker)
        if opens is None or time.time() < opens:
            paused = attacker in match.final_scouting_paused_sides
            await ctx.send(f"{ERROR_EMOJI} {scout_opening_text(opens, paused=paused)}", ephemeral=True)
            return
        final = await EloFinal.get(PydanticObjectId(match.final_id))
        nicknames = final.player_nicknames if final else {}
        names = [nicknames.get(participant.user_id, "Unknown player") for participant in match.participants]
        title = (f"Match against {names[1 - attacker]}" if match.participants[attacker].user_id == owner
                 else f"{names[attacker]} vs. {names[1 - attacker]}")
        text = scout_forward_text(match, attacker, title)
        if text is None:
            await ctx.send(f"{ERROR_EMOJI} The scout views are still being prepared. Try again shortly.",
                           ephemeral=True)
            return
        try:
            with tempfile.TemporaryDirectory() as directory:
                files = []
                for district, base in zip(FINAL_DISTRICTS, match.participants[1 - attacker].bases, strict=False):
                    filename = re.sub(r"[^a-z0-9_]", "", district.replace(" ", "_").lower())
                    path = Path(directory) / f"{filename}.webp"
                    if not await download_file(base.image, str(path)):
                        await ctx.send(f"{ERROR_EMOJI} Scout images could not be downloaded. Try again.",
                                       ephemeral=True)
                        return
                    if path.stat().st_size > 20 * 1024 * 1024:
                        await ctx.send(f"{ERROR_EMOJI} The {district} scout image is too large to send. Notify a host.",
                                       ephemeral=True)
                        return
                    files.append(ipy.File(str(path)))
                await ctx.author.send(text, files=files, allowed_mentions=ipy.AllowedMentions.none())
        except ipy.errors.Forbidden:
            await ctx.send(f"{ERROR_EMOJI} Could not send the scout images. Send a DM to Elo Bot and try again.",
                           ephemeral=True)
            return
        except ipy.errors.HTTPException as error:
            message = ("Discord rejected the scout images as too large. Notify a host."
                       if error.status == 413 else "Scout images could not be sent. Try again.")
            await ctx.send(f"{ERROR_EMOJI} {message}", ephemeral=True)
            return
        except (aiohttp.ClientError, TimeoutError, OSError):
            await ctx.send(f"{ERROR_EMOJI} Scout images could not be sent. Try again.", ephemeral=True)
            return
        await ctx.send(f"{SUCCESS_EMOJI} The scout images are sent to your DMs.", ephemeral=True)

    @base_group.subcommand(sub_cmd_name="view", sub_cmd_description="View the bases of the match")
    @ipy.check(ipy.has_any_role(*LVL3_ROLES))
    @ipy.slash_option(
        name="player",
        description="A player of the match",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1)
        ]
    )
    async def match_base_view(self, ctx: ipy.SlashContext, player: int = 0):
        await ctx.defer(ephemeral=True)

        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True
            )
            return

        await self._send_match_bases(ctx, match, player)

    async def _send_match_bases(self, ctx: ipy.SlashContext | ipy.ComponentContext, match: Match, player: int):
        # permission: only players, hosts, or bot owner
        participant_ids = [p.user_id for p in match.participants]
        viewer_is_player = str(ctx.author.id) in participant_ids
        opponent = 0 if player == 1 else 1
        host_id = match.hosts[opponent] if match.is_war else match.hosts[0]
        viewer_is_host = str(ctx.author.id) == host_id
        if not (viewer_is_player or viewer_is_host or str(ctx.author.id) == str(self.bot.owner.id)):
            await ctx.send(f"{ERROR_EMOJI} Only the host and the players are allowed to view the bases.",
                           ephemeral=True)
            return

        if viewer_is_player:
            player = participant_ids.index(str(ctx.author.id))

        # resolve which participant to display
        p_idx = 0 if player == 0 else 1
        participant: Participant = match.participants[p_idx]

        # for mentions
        player_user = await self.bot.fetch_user(participant.user_id)

        current_base_links = [b.link for b in participant.bases if b]
        helper_docs = await BaseLayout.find(
            {"$or": [{"link": {"$in": current_base_links}}, {"previous_links": {"$in": current_base_links}}]},
            BaseLayout.quality != "Private"
        ).to_list()
        helper_links = {link for doc in helper_docs for link in (doc.link, *doc.previous_links)}
        hide_helper_bases = viewer_is_player

        embeds = []
        index = -1
        for base in participant.bases:
            index += 1
            district = match.final_districts[index] if index < len(match.final_districts) else "Unknown"
            embed = ipy.Embed(
                title=f"**{district}**",
                footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
                color=embed_color()
            )

            if not base:
                embed.set_image(UNAVAILABLE_IMAGE)
                embed.description = f"{IMPORTANT_EMOJI} Base missing.\n"
            else:
                if hide_helper_bases and (base.base_quality or base.link in helper_links):
                    embed.set_image(base.image if is_final_match(match) and base.image else UNAVAILABLE_IMAGE)
                    embed.description = "This is a helpers' base"
                else:
                    embed.set_image(base.image)
                    embed.description = format_base_link(base.link)

            embeds.append(embed)

        if not hide_helper_bases:
            await HelperBaseHandoff(match, (1 - p_idx,)).record_attempt()
        await ctx.send(f"Here are {player_user.mention}'s Bases", embeds=embeds, ephemeral=True)
