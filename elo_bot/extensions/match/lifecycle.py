import logging
import re
from datetime import datetime

import anyio
import interactions as ipy
from interactions import utils
from pymongo.errors import PyMongoError

import elo_bot.features.hosting.war.result_store as result_store
from elo_bot.features.hosting.sequential.service import restart_watchers
from elo_bot.discord.decorators import acknowledge_silently, ignore_repeated_clicks
from elo_bot.discord.interactions import confirm_prompt, payload_roles, reply_privately
from elo_bot.config.emojis import (
    ERROR_EMOJI,
    IMPORTANT_EMOJI,
    SUCCESS_EMOJI,
)
from elo_bot.config.ids import (
    COMMAND_CHANNEL,
    LVL2_ROLES,
    MATCH_CHANNEL,
    STAFF_ROLE,
)
from elo_bot.config.presentation import (
    CLAN_LINK_PREFIX,
    FOOTER_TEXT,
)
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import Match, Participant, Player
from elo_bot.discord.members import member_guild
from elo_bot.discord.mentions import mention_user, member_names
from elo_bot.extensions.match.groups import base
from elo_bot.features.base_store.preparation import BASE_STORE_RESERVATION_LOCK
from elo_bot.features.base_store.storage import BaseStoreReleaseConflict, BaseStoreReleaseDenied
from elo_bot.core.finals import is_final_match
from elo_bot.features.matches.challenges import CHALLENGE_ACCEPT_LOCK
from elo_bot.features.matches.cleanup import (
    delete_unreserved_match,
    has_pending_match_operation,
    has_reserved_match_slots,
)
from elo_bot.features.matches.controls import check_current_match
from elo_bot.features.matches.lifecycle import (
    build_district_confirmation_modal,
    cancel_match,
    confirm_match,
    get_district_options,
)
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.matches.messages import (
    SUBMIT_BASES_HINT,
    match_message_embeds,
)
from elo_bot.features.matches.recovery import repair_match_messages
from elo_bot.features.matches.resources import append_helper_task
from elo_bot.features.matches.thread_cleanup import (
    delete_thread_after_confirmation, finish_deleted_thread, prepare_deleted_thread_locked,
    reconcile_deleted_thread, resume_deleted_thread_effects,
)
from elo_bot.features.matches.timing import awaiting_scheduled_start
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK
from elo_bot.features.queue.state import remove_matched_queue_attempts
from elo_bot.features.results.operations import (
    ResultOperationConflict,
)


class MatchLifecycleCommands:
    @ipy.component_callback(re.compile(r"^district_select\|\w+\|\d+$"))
    @acknowledge_silently
    async def district_select(self, ctx: ipy.ComponentContext):
        _, token, index = ctx.custom_id.split("|")
        match = await Match.find_one(Match.token == token)
        if match is not None and any(p.queue_attempt_id for p in match.participants):
            async with QUEUE_OPERATION_LOCK:
                match = await Match.find_one(Match.token == token)
                await self._select_match_district(ctx, match, index)
        elif match is not None and match.is_challenge:
            # Acceptance reads the districts under this lock, so a choice cannot land after it commits.
            async with CHALLENGE_ACCEPT_LOCK:
                match = await Match.find_one(Match.token == token)
                if match is not None and all(participant.confirmed for participant in match.participants):
                    await reply_privately(ctx, f"{ERROR_EMOJI} The challenge is already accepted, "
                                               "so its districts are fixed.")
                    return
                await self._select_match_district(ctx, match, index)
        else:
            await self._select_match_district(ctx, match, index)

    async def _select_match_district(self, ctx: ipy.ComponentContext, match: Match | None, index: str) -> None:
        """Save one district pick and show it as the select's choice; the caller deferred with `edit_origin`."""
        if ctx.channel and int(ctx.channel.id) == COMMAND_CHANNEL and not str(ctx.author.id) in ctx.message.content:
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot interact with another user's components.")
            return

        if not match:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} It seems that this match is **cancelled**.",
                                  components=utils.misc_utils.disable_components(*ctx.message.components))
            return

        if not await check_current_match(ctx, match):
            return
        if is_final_match(match):
            await reply_privately(ctx, f"{ERROR_EMOJI} Final districts are fixed. "
                                       "A manager can resume its thread with `/final round start`.")
            return
        if match.thread:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} The match is already in process, is too late to select "
                                          "districts now.",
                                  components=utils.misc_utils.disable_components(*ctx.message.components))
            return

        district_index = int(index)
        district_options = get_district_options(
            match.wizard_valley_available,
            match.capital_peak_available,
        )
        selected_district = ctx.values[0]
        if district_index >= len(district_options) or selected_district not in district_options[district_index]:
            await reply_privately(ctx, f"{ERROR_EMOJI} That district is not available for this match.")
            return

        participant = next(p for p in match.participants if p.user_id == str(ctx.author.id))
        if participant.queue_districts_locked:
            await reply_privately(ctx, f"{ERROR_EMOJI} Your districts are already locked for this match.")
            return
        participant.districts[district_index] = selected_district
        await match.save_changes()

        # Every surface that offers these picks keeps the three district selects in its first three rows.
        components = ctx.message.components
        for option in components[district_index].components[0].options:
            option.default = option.value == selected_district
        await ctx.edit_origin(components=components)

    @ipy.component_callback(re.compile(r"^confirm_occupied_match\|\w+$"))
    async def confirm_occupied_match_button(self, ctx: ipy.ComponentContext):
        _, token = ctx.custom_id.split("|")
        match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.send(f"{ERROR_EMOJI} It seems that this match is **cancelled**.", ephemeral=True)
            return
        if is_final_match(match):
            await ctx.send(f"{ERROR_EMOJI} Final districts are fixed. "
                           "A manager can resume its thread with `/final round start`.", ephemeral=True)
            return

        await ctx.send_modal(build_district_confirmation_modal(
            token,
            match.wizard_valley_available,
            match.capital_peak_available,
        ))

    @ipy.modal_callback(re.compile(r"^confirm_occupied_match_modal\|\w+$"))
    @acknowledge_silently
    async def confirm_occupied_match_modal(self, ctx: ipy.ModalContext, **response):
        async with QUEUE_OPERATION_LOCK:
            await self._confirm_occupied_match_modal(ctx, response)

    async def _confirm_occupied_match_modal(self, ctx: ipy.ModalContext, response) -> None:
        _, token = ctx.custom_id.split("|")
        match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.edit(ctx.message, content=f"{ERROR_EMOJI} It seems that this match is **cancelled**.",
                           components=[])
            return
        if is_final_match(match):
            await reply_privately(ctx, f"{ERROR_EMOJI} Final districts are fixed. "
                                       "A manager can resume its thread with `/final round start`.")
            return

        selected_districts = [
            response[f"inline_district|{token}|{index}"][0]
            for index in range(3)
        ]
        district_options = get_district_options(
            match.wizard_valley_available,
            match.capital_peak_available,
        )
        if any(district not in options for district, options in zip(selected_districts, district_options)):
            await reply_privately(ctx, f"{ERROR_EMOJI} One or more districts are not available for this match.")
            return

        participant = next(p for p in match.participants if p.user_id == str(ctx.author.id))
        opponent = next(p for p in match.participants if p.user_id != str(ctx.author.id))
        participant.districts = selected_districts
        outcome = await self._confirm_match_participant(ctx, match, participant, opponent, token)
        if outcome is not None:
            # The reminder that offered Confirm Match is answered; its button would only repeat the confirmation.
            await ctx.edit(ctx.message, content=outcome, components=[])

    @ipy.component_callback(re.compile(r"^match_confirm\|\w+$"))
    @ignore_repeated_clicks
    @acknowledge_silently
    async def match_confirm_button(self, ctx: ipy.ComponentContext):
        async with QUEUE_OPERATION_LOCK:
            await self._match_confirm_button(ctx)

    async def _match_confirm_button(self, ctx: ipy.ComponentContext) -> None:
        if ctx.channel and int(ctx.channel.id) == COMMAND_CHANNEL and not str(ctx.author.id) in ctx.message.content:
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot interact with another user's components.")
            return

        _, token = ctx.custom_id.split("|")
        match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} It seems that this match is **cancelled**.",
                                  components=utils.misc_utils.disable_components(*ctx.message.components))
            return

        participant = next(p for p in match.participants if p.user_id == str(ctx.author.id))
        opponent = next(p for p in match.participants if p.user_id != str(ctx.author.id))
        for position, district in zip(("1st", "2nd", "3rd"), participant.districts):
            if not district:
                await reply_privately(ctx, f"{ERROR_EMOJI} Please select a district for the {position} select menu.")
                return

        outcome = await self._confirm_match_participant(ctx, match, participant, opponent, token)
        if outcome is None:
            return
        embed = ctx.message.embeds[0]
        embed.title = "**Match Confirmed**"
        embed.description = SUBMIT_BASES_HINT
        guild = await member_guild(ctx)
        member = await guild.fetch_member(opponent.user_id)
        embed.add_field(name="**Opponent**", value=mention_user(member, opponent.user_id))
        submit_bases_button = ipy.Button(
            style=ipy.ButtonStyle.GRAY,
            label="Submit Bases",
            emoji="📥",
            custom_id=f"submit_bases|{token}",
        )
        await ctx.edit_origin(content=outcome, embeds=match_message_embeds(ctx.message.embeds),
                              components=[ipy.ActionRow(submit_bases_button)])

    async def _confirm_match_participant(
            self, ctx, match: Match, participant: Participant, opponent: Participant, token: str,
    ) -> str | None:
        """Confirm `participant`, creating the thread once both have; returns the outcome for the caller's message."""
        if participant.confirmed:
            await reply_privately(ctx, f"{ERROR_EMOJI} You have already confirmed this match.")
            return None

        participant.confirmed = True
        if match.confirmation_tracking:
            participant.confirmed_at = datetime.now().timestamp()
            participant.confirmation_method = "manual"
        await match.save_changes()

        if not all(p.confirmed for p in match.participants):
            return f"{SUCCESS_EMOJI} The match is **confirmed**, now waiting for your opponent to confirm!"

        try:
            thread_id = await confirm_match(self.bot, token)
        except Exception:  # noqa: BROAD_EXCEPT_OK - the confirmation is committed and the sweep retries publication
            logging.exception("Match %s confirmed but its thread publication is incomplete", token)
            return f"{IMPORTANT_EMOJI} The match is confirmed. Its thread publication is incomplete and will be retried."
        return (f"{SUCCESS_EMOJI} The match is **confirmed**, please determine the match "
                f"timing with your opponent in <#{thread_id}>")

    @ipy.component_callback(re.compile(r"^delete_thread\|\w+$"))
    async def delete_thread_button(self, ctx: ipy.ComponentContext):
        await ctx.defer(ephemeral=True)

        # The roles this click's own payload carried; Confirm must still carry them.
        if not set(LVL2_ROLES) & (payload_roles(ctx) or frozenset()):
            await ctx.send(f"{ERROR_EMOJI} You are not allowed to delete the thread.", ephemeral=True)

            return

        await delete_thread_after_confirmation(self.bot, ctx, roles=LVL2_ROLES)

    @ipy.component_callback(re.compile(r"^reveal_opponent\|\w+$"))
    @ignore_repeated_clicks
    @acknowledge_silently
    async def reveal_opponent_button(self, ctx: ipy.ComponentContext):
        if ctx.channel and int(ctx.channel.id) == COMMAND_CHANNEL and not ctx.message.contains_mention(ctx.author):
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot interact with another user's components.")
            return

        _, token = ctx.custom_id.split("|", 1)
        match = await Match.find_one(Match.token == token)
        if not match:
            await ctx.edit_origin(content=f"{ERROR_EMOJI} It seems that this match has been cancelled.",
                                  components=utils.misc_utils.disable_components(*ctx.message.components))
            return

        opponent = next(p for p in match.participants if p.user_id != str(ctx.author.id))

        submit_bases_button = ipy.Button(
            style=ipy.ButtonStyle.GRAY,
            label="Submit Bases",
            emoji="📥",
            custom_id=f"submit_bases|{token}",
        )

        guild = await member_guild(ctx)
        member = await guild.fetch_member(opponent.user_id)
        ctx.message.embeds[0].add_field(name="**Opponent**", value=mention_user(member, opponent.user_id))
        await ctx.edit_origin(
            content=f"{SUCCESS_EMOJI} Your opponent is now revealed, and you cannot cancel the match anymore.",
            embeds=match_message_embeds(ctx.message.embeds), components=[ipy.ActionRow(submit_bases_button)],
        )

    @ipy.component_callback(re.compile(r"^match_cancel\|\w+$"))
    async def match_cancel_button(self, ctx: ipy.ComponentContext):
        await ctx.defer(ephemeral=True)

        if ctx.channel and int(ctx.channel.id) == COMMAND_CHANNEL and not str(ctx.author.id) in ctx.message.content:
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        _, token = ctx.custom_id.split("|")

        await self._cancel_match(ctx, token)

    async def _cancel_match(self, ctx: ipy.ComponentContext, token: str) -> None:
        # DB/JSON fetches
        match = await Match.find_one(Match.token == token)

        author_id = str(ctx.author.id)
        author_player = await Player.find_one(Player.user_id == author_id)

        # cooldown: once per 7 days
        last_cancel_ts = author_player.last_cancel if author_player else None
        if last_cancel_ts:
            last_cancel = datetime.fromtimestamp(last_cancel_ts)
            if (datetime.now() - last_cancel).days <= 7:
                await reply_privately(ctx, f"{ERROR_EMOJI} You can only cancel a match once every week.")
                return

        # match must exist and not have started
        if not match:
            await ctx.message.edit(components=utils.misc_utils.disable_components(*ctx.message.components), context=ctx)
            await reply_privately(ctx, f"{ERROR_EMOJI} It seems that this match is invalidated.")
            return

        if not await check_current_match(ctx, match):
            return
        if is_final_match(match):
            await reply_privately(ctx, f"{ERROR_EMOJI} Ask a manager to cancel the Final with `/final cancel`.")
            return
        if match.thread:
            await reply_privately(ctx, f"{ERROR_EMOJI} The match has already started.")
            return

        used = await confirm_prompt(
            ctx, "Are you sure that you would like to **cancel** the match? "
                 "You may only perform this action once in a week.\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            # Only the prompt expires; the match card keeps its controls.
            return
        async with QUEUE_OPERATION_LOCK:
            current_match = await Match.find_one(Match.token == token)
            deleted = False
            if current_match is not None and current_match.id == match.id:
                await remove_matched_queue_attempts(match)
                deleted = await delete_unreserved_match(match, pre_thread=True, missing_ok=False)
        if not deleted:
            await used.edit_origin(
                content=f"{ERROR_EMOJI} The match changed while cancellation was being confirmed. It was not cancelled.",
                components=[],
            )
            return

        # figure out players (assumes exactly two participants)
        p1_id = match.participants[0].user_id if match.participants else None
        p2_id = match.participants[1].user_id if len(match.participants) > 1 else None

        forfeited_id = author_id
        innocent_id = p2_id if p1_id == forfeited_id else p1_id

        try:
            if innocent_id:
                innocent_player = await Player.find_one(Player.user_id == innocent_id)
                if innocent_player:
                    innocent_player.priority = True
                    await innocent_player.save_changes()

            if author_player:
                author_player.last_cancel = datetime.now().timestamp()
                await author_player.save_changes()
        except PyMongoError:
            logging.exception("Cancelled match %s has incomplete player bookkeeping", token)
            await used.edit_origin(
                content=f"{ERROR_EMOJI} The match was removed, but saving cancellation cooldown or opponent priority "
                        "failed. Please contact staff.",
                components=[],
            )
            return

        # DM notifications (best-effort)
        forfeited_user = await self.bot.fetch_user(forfeited_id)
        innocent_user = await self.bot.fetch_user(innocent_id)

        if innocent_user:
            try:
                await innocent_user.send(
                    f"{IMPORTANT_EMOJI} Unfortunately, "
                    f"{forfeited_user.mention if forfeited_user else 'the opponent'} "
                    f"has decided to **cancel** the match against you. Please find a new match. "
                    f"If this happens repeatedly, please report it to staff!"
                )
            except ipy.errors.Forbidden:
                pass

        if forfeited_user:
            try:
                await forfeited_user.send(
                    f"{IMPORTANT_EMOJI} The match is **cancelled**. "
                    f"Next time please make sure your schedule is free when finding a match!"
                )
            except ipy.errors.Forbidden:
                pass

        for actionrow in ctx.message.components:
            for component in actionrow.components:
                component.disabled = True
        await ctx.message.edit(components=ctx.message.components, context=ctx)
        await used.edit_origin(
            content=f"{SUCCESS_EMOJI} Match successfully cancelled. "
                    "You may only cancel once per week—please ensure your schedule is clear next time.",
            components=[],
        )

    @base.subcommand(sub_cmd_name="list", sub_cmd_description="List the upcoming matches")
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def match_list(self, ctx: ipy.SlashContext, hidden: bool = False):
        await ctx.defer(ephemeral=hidden)

        now = int(datetime.now().timestamp())
        matches = await Match.find({"scheduled_times": {"$gte": now}, "thread": {"$ne": None}}).to_list()
        rows: list[tuple[int, tuple[str, ...], str | None]] = []
        for match in matches:
            if (is_final_match(match) or not match.thread or len(match.participants) != 2
                    or match.is_autowin or match.autowin_winner_id or match.result_operation or match.recorded_match_id):
                continue
            players = tuple(participant.user_id for participant in match.participants)
            for side in (range(2) if match.is_war else (0,)):
                scheduled = match.scheduled_times[side]
                if scheduled is None or scheduled < now or not awaiting_scheduled_start(match, side):
                    continue
                clan = match.scheduled_host_clans[side] or match.host_clans[side]
                rows.append((scheduled, (players[side],) if match.is_war else players, clan))
        rows.sort(key=lambda row: (row[0], row[1]))

        descriptions = []
        if rows:
            # Keep the listing within Discord's embed limit without making overflow member lookups.
            visible = rows[:12]
            guild = await member_guild(ctx)
            names = await member_names(guild, dict.fromkeys(player for _, players, _ in visible for player in players))
            display_length = 0
            for scheduled, players, clan in visible:
                ts = ipy.Timestamp.fromtimestamp(scheduled)
                participants = " vs. ".join(names[player] for player in players)
                kind = " (War)" if len(players) == 1 else ""
                row = (f"{participants}{kind}\n"
                       f"{ts.format(ipy.TimestampStyles.LongDateTime)} · {ts.format(ipy.TimestampStyles.RelativeTime)}")
                if clan:
                    row += f" · [Host Clan]({CLAN_LINK_PREFIX}{clan.lstrip('#')})"
                row_length = len(row.encode("utf-16-le")) // 2
                if display_length + row_length > 4000:
                    break
                descriptions.append(row)
                display_length += row_length + 2
            if len(rows) > len(descriptions):
                descriptions.append(f"{len(rows) - len(descriptions)} more upcoming starts.")

        embed = ipy.Embed(
            title="**Upcoming Elo Matches**",
            description="\n\n".join(descriptions) if descriptions else "No upcoming matches.",
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color()
        )
        await ctx.send(embed=embed, ephemeral=hidden, allowed_mentions=ipy.AllowedMentions.none())

    @ipy.Task.create(ipy.IntervalTrigger(hours=3))
    async def inactive_threads_delete(self):
        channel = await self.bot.fetch_channel(MATCH_CHANNEL)
        thread_list: ipy.ThreadList = await channel.fetch_all_threads()
        for thread in thread_list.threads:
            if not thread.name.startswith("🔴"):
                continue

            try:
                last_messages = await thread.fetch_messages(limit=1)
                if not last_messages:
                    continue

                last_message = last_messages[0]
                if datetime.now().timestamp() - last_message.created_at.timestamp() > 24 * 3600:
                    match = await Match.find_one(Match.thread == str(thread.id))
                    lock_key = match.token if match else f"thread:{thread.id}"
                    lock = result_store.RESULT_FINALIZATION_LOCKS.setdefault(lock_key, anyio.Lock())
                    async with lock:
                        match = await Match.find_one(Match.thread == str(thread.id))
                        if match and (has_pending_match_operation(match) or has_reserved_match_slots(match)):
                            continue
                        current_messages = await thread.fetch_messages(limit=1)
                        if not current_messages or (
                                datetime.now().timestamp() - current_messages[0].created_at.timestamp() <= 24 * 3600
                        ):
                            continue
                        async with BASE_STORE_RESERVATION_LOCK:
                            match = await Match.find_one(Match.thread == str(thread.id))
                            if match and (has_pending_match_operation(match) or has_reserved_match_slots(match)):
                                continue
                            await thread.delete()
                            effects = await prepare_deleted_thread_locked(self.bot, str(match.thread)) if match else None
                        await finish_deleted_thread(effects)
            except ipy.errors.HTTPException:
                logging.exception("Unable to delete inactive thread %s", thread.id)

    @ipy.Task.create(ipy.IntervalTrigger(minutes=10))
    async def auto_match_confirm(self):
        matches = await Match.find({
            "$or": [
                {"thread": None, "is_challenge": False},
                {"thread": {"$ne": None}, "times": [None, None], "old_msgs": [None, None],
                 "is_autowin": {"$ne": True}},
                # An accepted challenge whose thread publication failed.
                {"thread": None, "is_challenge": True, "participants.0.confirmed": True,
                 "participants.1.confirmed": True},
            ],
        }).to_list()

        for match in matches:
            try:
                await self._finish_match_confirmation(match)
            except Exception:  # noqa: BROAD_EXCEPT_OK - one match's failure must not stop the others' recovery
                logging.exception("Unable to finish match confirmation for %s; retrying on the next sweep", match.token)

    async def _finish_match_confirmation(self, match: Match) -> None:
        if is_final_match(match):
            return
        p0, p1 = match.participants[0], match.participants[1]

        if not (p0.confirmed and p1.confirmed):
            async with QUEUE_OPERATION_LOCK:
                match = await Match.find_one(Match.token == match.token)
                if not match or match.thread or match.is_challenge or is_final_match(match):
                    return
                p0, p1 = match.participants[0], match.participants[1]
                if p0.confirmed == p1.confirmed:
                    return
                now = datetime.now().timestamp()
                if now - match.matched_time < 43200:
                    return

                confirmed, other = (p0, p1) if p0.confirmed else (p1, p0)
                other.confirmed = True
                if match.confirmation_tracking:
                    other.confirmed_at = now
                    other.confirmation_method = "automatic"
                for i in range(3):
                    if not other.districts[i]:
                        other.districts[i] = confirmed.districts[i]
                try:
                    await match.save_changes()
                except PyMongoError:
                    logging.exception("Unable to save match confirmation for %s; retrying on the next sweep",
                                      match.token)
                    return

        async with match_message_lock(match.thread or match.token):
            await confirm_match(self.bot, match.token)

    @ipy.Task.create(ipy.IntervalTrigger(minutes=10))
    async def auto_match_cancel(self):
        matches = await Match.find().to_list()
        for match in matches:
            if match.is_challenge or is_final_match(match):
                continue

            p0, p1 = match.participants[0], match.participants[1]

            # skip if someone already confirmed
            if p0.confirmed or p1.confirmed:
                continue

            now = datetime.now().timestamp()
            if now - match.matched_time < 43200:
                continue

            await cancel_match(self.bot, match.token)

    @ipy.Task.create(ipy.IntervalTrigger(minutes=10))
    async def match_confirmation_remind(self):
        matches = await Match.find().to_list()
        now = datetime.now().timestamp()

        for match in matches:
            p0, p1 = match.participants[0], match.participants[1]

            # skip if both confirmed or both unconfirmed (equal states)
            if bool(p0.confirmed) == bool(p1.confirmed):
                continue

            # Keep the reminder at three quarters of the confirmation window.
            if now - match.matched_time < 32400:
                continue

            # find the unconfirmed participant and remind once
            for part in (p0, p1):
                if part.confirmed:
                    continue

                try:
                    user = await self.bot.fetch_user(int(part.user_id))

                    # avoid duplicate reminders if the last DM already warned them
                    dm = await user.fetch_dm(force=True)
                    last = await dm.fetch_messages(limit=1)
                    if last and last[0].content.startswith(f"{IMPORTANT_EMOJI} Please remember"):
                        break

                    await user.send(
                        f"{IMPORTANT_EMOJI} Please remember to confirm your match, thank you!\n\n"
                        f"*Please cancel the match, if you do not have time to play.*"
                    )
                except ipy.errors.HTTPException:
                    logging.exception("Unable to remind user %s to confirm match %s", part.user_id, match.token)
                break

    @ipy.Task.create(ipy.IntervalTrigger(minutes=5))
    async def repair_match_publications(self) -> None:
        async with self._match_publication_repair_lock:
            try:
                await restart_watchers(self.bot)
            except PyMongoError:
                logging.exception("Unable to resume Helper sequential watchers")
            matches = await Match.find({
                "result_operation.completed": True,
                "result_operation.published": False,
                "result_operation.cancelled": False,
            }).to_list()
            for match in matches:
                try:
                    await self._finalize_match_results(match.token)
                except (ipy.errors.HTTPException, PyMongoError, ResultOperationConflict):
                    logging.exception("Unable to retry result publication for match %s", match.token)
            await repair_match_messages(self.bot)
            await resume_deleted_thread_effects()

    @ipy.Task.create(ipy.IntervalTrigger(hours=6))
    async def match_data_clean_up(self):
        await resume_deleted_thread_effects()
        matches = await Match.find().to_list()

        for match in matches:
            if not match.thread:
                continue

            try:
                await self.bot.http.get_channel(int(match.thread))
            except ipy.errors.NotFound:
                pass
            except ipy.errors.HTTPException:
                logging.warning("Unable to confirm whether match %s's thread was deleted", match.token, exc_info=True)
                continue
            else:
                continue
            try:
                await reconcile_deleted_thread(self.bot, str(match.thread))
            except (BaseStoreReleaseConflict, BaseStoreReleaseDenied):
                logging.exception("Deleted match %s's base slot release remains pending", match.token)

    @ipy.listen(ipy.events.MessageCreate)
    async def on_message_create(self, event: ipy.events.MessageCreate):
        if not isinstance(event.message.channel, ipy.ThreadChannel):
            return

        if f"<@&{STAFF_ROLE}>" not in event.message.content:
            return

        # find the match whose thread is this channel
        match = await Match.find_one(Match.thread == str(event.message.channel.id))
        if match is None or match.final_superseded or match.final_result_id:
            return
        parent_id = match.routing_channel_id if is_final_match(match) else MATCH_CHANNEL
        if event.message.channel.parent_id != parent_id:
            return

        author_id = str(event.message.author.id)
        if author_id not in {str(match.participants[0].user_id), str(match.participants[1].user_id)}:
            return

        await append_helper_task(match.thread, author_id)
