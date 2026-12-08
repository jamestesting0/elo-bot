import asyncio
import copy
import functools
import logging
import re
from dataclasses import replace
from datetime import datetime
from time import time
from collections.abc import Awaitable, Callable
from typing import assert_never

import interactions as ipy
from pymongo.errors import PyMongoError
from interactions import utils

import elo_bot.features.base_store.publication as base_store_publication
import elo_bot.features.hosting.live.helper_live as helper_live
import elo_bot.features.hosting.live.live_start as live_start
import elo_bot.features.hosting.sequential.service as sequential_service
import elo_bot.features.hosting.war.helper_host as helper_host
import elo_bot.features.hosting.war.war_start as war_start
from elo_bot.discord.decorators import acknowledge_privately, acknowledge_silently, ignore_repeated_clicks
from elo_bot.discord.interactions import confirm_prompt, reply_privately
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.config.emojis import (
    ERROR_EMOJI,
    IMPORTANT_EMOJI,
    SUCCESS_EMOJI,
)
from elo_bot.config.game import (
    DISTRICT_CHOICES,
    HOST_CLAN_CHOICES,
)
from elo_bot.config.ids import (
    BOT_ID,
    GUILD_IDS,
    LVL2_ROLES,
    MATCH_CHANNEL,
)
from elo_bot.discord.embeds import embed_color
from elo_bot.core.parsing import future_schedule_timestamp
from elo_bot.core.raid_weekend import is_raid_weekend
from elo_bot.db import Match, Player
from elo_bot.discord.channel_edits import schedule_channel_name_edit
from elo_bot.discord.concurrency import CHANNEL_USER_CONCURRENCY_BUCKET
from elo_bot.discord.members import member_guild
from elo_bot.features.base_store.match_adapters import (
    construct_occupied_slots_error, construct_start_slot_instruction, get_start_base_store_slot_availability,
)
from elo_bot.extensions.match.groups import base, war_group
from elo_bot.features.base_store.controls import stored_base_control_refusal
from elo_bot.features.base_store.live import live_stores, ready_live_reservation_id
from elo_bot.features.base_store.models import (
    StoredBaseActionRequest,
    bind_legacy_store_message,
    stored_base_matches,
)
from elo_bot.features.base_store.slots import (
    get_participant_base_store,
)
from elo_bot.features.base_store.start import StoredStartState, held_store, shared_store_clan
from elo_bot.features.finals.matches import schedule_final_match
from elo_bot.features.finals.labels import match_player_links
from elo_bot.core.finals import FinalError, is_final_match
from elo_bot.features.hosting.autostart_clans import available_autostart_clans
from elo_bot.features.hosting.live import live_reservations
from elo_bot.features.hosting.live.preflight import LivePreflight
from elo_bot.features.hosting.sequential.runs import open_run_refusal
from elo_bot.features.hosting.start_ui import SCHEDULED_START, scheduled_start_message, scheduled_thread_embed, start_components
from elo_bot.features.hosting.war.confirmation import PendingBaseConfirmation, confirm_pending_opponent_bases
from elo_bot.features.hosting.war.district_selection import match_district_index, started_host_clan_tag
from elo_bot.features.matches.controls import (
    check_match_control, reject_outdated_match_control, update_match_control, check_current_match,
)
from elo_bot.features.matches.lifecycle import send_warnings
from elo_bot.features.matches.message_lock import coordinated_match_message, match_message_lock
from elo_bot.features.finals.publication import refresh_bracket
from elo_bot.features.matches.announcements import (
    THREAD_FIELDS, announcement_embed, clan_value, host_value, match_embed, set_fields,
)
from elo_bot.features.matches.messages import (
    MatchMessagePublicationError,
    MatchMessageState,
    publish_match_message,
)
from elo_bot.features.matches.resources import (
    append_helper_task,
    available_resource_clans_text,
    claim_resource_clan,
    is_clan_available,
    is_resource_clan_locked,
    is_resource_match_side_locked,
    resource_clan_name,
    try_reserve_resource_clan,
    try_reserve_resource_match_side,
)
from elo_bot.features.matches.timing import awaiting_scheduled_start, hosting_started
from elo_bot.features.matches.tips import choose_tip
from elo_bot.core.match_results import is_match_finished
from elo_bot.features.finals.hosting import check_final_start


async def publish_saved_change(ctx: ipy.ComponentContext, saved: str, *args, **kwargs) -> bool:
    """Publish a thread change whose database write already committed; if that fails, say what was saved.

    The publication marks the message **Match Update Incomplete**; a generic error would wrongly suggest that
    nothing changed.
    """
    try:
        await publish_match_message(ctx, *args, **kwargs)
    except (ipy.errors.HTTPException, MatchMessagePublicationError, PyMongoError):
        logging.exception("A saved change to match message %s could not be published", ctx.message.id)
        await reply_privately(ctx, f"{IMPORTANT_EMOJI} {saved} The match message could not be updated. "
                                   f"Ask a staff member to check the match status.")
        return False
    return True



def abort_permission_refusal(match: Match, index: int, author: ipy.Member) -> str | None:
    """The Abort button's rule: a side with a host is aborted by its host, a side without one by LVL2 staff."""
    hosts = {match.hosts[index]} if match.is_war else set(match.hosts)
    hosts.discard(None)
    if hosts:
        allowed = str(author.id) in hosts
    else:
        allowed = any(author.has_role(role) for role in LVL2_ROLES)
    return None if allowed else f"{ERROR_EMOJI} You are not the host of this match."

class MatchHostingCommands:
    @ipy.Task.create(ipy.IntervalTrigger(minutes=20))
    async def host_notify(self):
        ts = int(datetime.now().timestamp())
        matches = await Match.find_all().to_list()

        for match in matches:
            if not match.thread:
                continue

            if match.is_war:
                # check both slots
                for i in range(2):
                    if match.times[i] and (match.times[i] - 3600 - ts) < 1200 and not match.hosts[i]:
                        date = datetime.fromtimestamp(match.times[i] - 3600)
                        task = ipy.Task(
                            functools.partial(send_warnings, self.bot, match.token),
                            ipy.DateTrigger(date),
                        )
                        task.start()
            else:
                # non-war: check single time/host
                if match.times[0] and (match.times[0] - 3600 - ts) < 1200 and not match.hosts[0]:
                    date = datetime.fromtimestamp(match.times[0] - 3600)
                    task = ipy.Task(
                        functools.partial(send_warnings, self.bot, match.token),
                        ipy.DateTrigger(date),
                    )
                    task.start()

    async def _start_war(self, ctx: ipy.SlashContext | ipy.ComponentContext, player: int,
                         clan: str | None, host: ipy.User = None, slot: str = None,
                         automatic: bool = False, district: str | None = None,
                         stored_reservation_id: str | None = None, sequential: bool | None = False):
        from_schedule = scheduled_start_message(ctx) is not None
        if not from_schedule:
            await ctx.defer(ephemeral=True)

        if not host:
            host = ctx.author

        match: Match | None = await Match.find_one(Match.thread == str(ctx.channel.id))
        if not match:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use "
                           f"this command in a 1v1 thread!", ephemeral=True)
            return

        if not await check_current_match(ctx, match):
            return
        if isinstance(ctx, ipy.ComponentContext) and ctx.custom_id.startswith("start_match|") and (
                refusal := stored_base_control_refusal(
                    match, player, ctx.author, self.bot.owner.id, side_player_may_act=False,
                )
        ):
            await ctx.send(refusal, ephemeral=True)
            return
        if is_match_finished(match, player=player):
            player_id = match.participants[player].user_id
            await ctx.send(f"{ERROR_EMOJI} The match has already finished for <@{player_id}>.", ephemeral=True)
            return

        if refusal := await open_run_refusal(match, player):
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return
        if sequential is None:
            sequential = automatic and district is None and is_final_match(match)
        if sequential and (district is not None or not is_final_match(match)):
            await ctx.send(f"{ERROR_EMOJI} Sequential hosting plays all seven districts of a Final match. "
                           "Leave `district` blank.", ephemeral=True)
            return

        if automatic and district is not None:
            if not match.is_war:
                await ctx.send(f"{ERROR_EMOJI} This is not a war-style match.", ephemeral=True)
                return
            host_clan_tag = started_host_clan_tag(match, player)
            if host_clan_tag is None:
                await ctx.send(
                    f"{ERROR_EMOJI} You can only select a district after this side of the match has started.",
                    ephemeral=True,
                )
                return
            if match_district_index(match, district) is None:
                await ctx.send(
                    f"{ERROR_EMOJI} **{district}** is not one of this match's districts.",
                    ephemeral=True,
                )
                return
            if clan is not None and clan != host_clan_tag:
                await ctx.send(
                    f"{ERROR_EMOJI} This side of the match is hosted in **{await resource_clan_name(host_clan_tag)}**. "
                    "Select that clan for a district rerun.",
                    ephemeral=True,
                )
                return
            clan_obj = await self.coc_client.get_clan(host_clan_tag)
            side_reservation = await try_reserve_resource_match_side(str(match.token), player)
            if side_reservation is None:
                await ctx.send(
                    f"{ERROR_EMOJI} A Helper job is already running for this side of the match.",
                    ephemeral=True,
                )
                return
            try:
                await helper_host.host_war_district_automatically(
                    self,
                    ctx,
                    helper_host.AutomaticWarDistrictHost(
                        match=match,
                        player=player,
                        clan=clan_obj,
                        district=district,
                        requested_by=str(ctx.author.id),
                    ),
                )
            finally:
                side_reservation.release()
            return

        try:
            await check_final_start(match, player)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return

        stored_clan, stored_slot = get_participant_base_store(match.participants[player])
        if isinstance(ctx, ipy.ComponentContext) and ctx.custom_id.startswith("start_match|"):
            request = StoredBaseActionRequest(match.token, player, stored_reservation_id, int(ctx.message.id))
            store = match.participants[player].base_store
            if (
                    not stored_base_matches(match, request) or (clan, slot) != (stored_clan, stored_slot)
                    or (store is not None and store.ready is False)
            ):
                failure = f"{ERROR_EMOJI} This message no longer has an active stored-base reservation."
                await base_store_publication.mark_store_unavailable(ctx.message)
                await ctx.send(failure, ephemeral=True)
                return
            if not await bind_legacy_store_message(match, player, int(ctx.message.id)):
                failure = f"{ERROR_EMOJI} The stored-base reservation changed; the match was not started."
                await base_store_publication.mark_store_unavailable(ctx.message)
                await ctx.send(failure, ephemeral=True)
                return
        if stored_clan and not isinstance(ctx, ipy.SlashContext) and not from_schedule:
            clan = stored_clan
            slot = stored_slot

        # prevent re-init if already set up as a live (non-war) match with a time
        if not match.is_war and match.times[0]:
            await ctx.send(f"{ERROR_EMOJI} A live match is already initiated.", ephemeral=True)
            return

        if automatic and hosting_started(match, player):
            await ctx.send(f"{ERROR_EMOJI} The match has already started.", ephemeral=True)
            return

        if isinstance(ctx, ipy.SlashContext) or from_schedule:
            participant = match.participants[player]
            store = held_store(participant)
            if (participant.base_store is not None or participant.opponent_bases_stored) and (
                    store is None or (store.reservation_id is not None and store.message_id is None)
                    or ((from_schedule or clan is None) and store.ready is False)
            ):
                await ctx.send(
                    f"{ERROR_EMOJI} Base storage is incomplete. Wait for **Bases Stored**, "
                    "or use its Undo control before storing again.", ephemeral=True,
                )
                return

        if not await confirm_pending_opponent_bases(
                ctx,
                PendingBaseConfirmation(match=match, player=player),
        ):
            return

        opponent = 0 if player else 1
        opponent_id = match.participants[opponent].user_id

        stored_start = None
        raid_weekend = is_raid_weekend()
        if from_schedule or clan is None or (raid_weekend and isinstance(ctx, ipy.SlashContext)):
            store = held_store(match.participants[player])
            if store is None and raid_weekend and int(self.bot.user.id) == BOT_ID:
                await ctx.send(
                    f"{ERROR_EMOJI} You can only start a match with ready stored bases during the raid weekend.",
                    ephemeral=True,
                )
                return
            if store is not None:
                if clan is not None and clan != store.clan_tag:
                    await ctx.send(
                        f"{ERROR_EMOJI} This player's bases are stored in **{await resource_clan_name(store.clan_tag)}**, "
                        f"**{store.slot}**. "
                        "Start the match in that clan.", ephemeral=True,
                    )
                    return
                clan, slot = store.clan_tag, store.slot
                stored_start = StoredStartState.capture_stores(match, (player,))

        player_id = match.participants[player].user_id
        if (
            not automatic
            and player_id == str(host.id)
            and str(host.id) != str(self.bot.owner.id)
        ):
            await ctx.send(f"{ERROR_EMOJI} You cannot host your own matches.", ephemeral=True)
            return

        side_reservation = await try_reserve_resource_match_side(str(match.token), player)
        if not side_reservation:
            await ctx.send(f"{ERROR_EMOJI} This side of the match is already being started.", ephemeral=True)
            return
        reservation = None
        try:
            if clan is None:
                for tag in await available_autostart_clans(
                        self.bot, live=False, preferred=match.scheduled_host_clans[player]):
                    reservation = await try_reserve_resource_clan(tag)
                    if reservation:
                        if await is_clan_available(tag):
                            break
                        reservation.release()
                        reservation = None
                if reservation is None:
                    await ctx.send(f"{ERROR_EMOJI} No Helper clans are available for this side of the match.",
                                   ephemeral=True)
                    return
                clan = reservation.clan_tag
            clan_obj = await self.coc_client.get_clan(clan)
            reservation = reservation or await try_reserve_resource_clan(clan_obj.tag)
            if reservation and isinstance(ctx, ipy.ComponentContext) and ctx.custom_id.startswith("start_match|"):
                refreshed_match = await Match.find_one(match.base_store_filter(player))
                if not refreshed_match:
                    failure = f"{ERROR_EMOJI} The stored-base reservation changed; the match was not started."
                    await base_store_publication.mark_store_unavailable(ctx.message)
                    await ctx.send(failure, ephemeral=True)
                    return
                match = refreshed_match
            if not reservation or not await is_clan_available(clan_obj.tag):
                alternatives = "" if stored_start is not None else f"\n\n{await available_resource_clans_text()}"
                await ctx.send(f"{ERROR_EMOJI} **{clan_obj.name}** is currently occupied.{alternatives}", ephemeral=True)
                return
            if not automatic and stored_start is not None:
                slot_instruction = ""
            elif not automatic:
                available_slots, slot_owners = await get_start_base_store_slot_availability(
                    clan_obj.tag, match.thread, bot=self.bot,
                )
                if not available_slots:
                    await ctx.send(
                        construct_occupied_slots_error(clan_obj.tag, clan_obj.name, slot_owners),
                        ephemeral=True,
                    )
                    return
                slot_instruction = construct_start_slot_instruction(available_slots, clan_obj.name)

            if automatic and sequential:
                await sequential_service.host_war_sequentially(
                    self.bot,
                    ctx,
                    helper_host.AutomaticWarHost(
                        match=match,
                        player=player,
                        clan=clan_obj,
                        host=host,
                        clan_reservation=reservation,
                        side_reservation=side_reservation,
                        stored_start=stored_start,
                    ),
                )
                return

            if automatic:
                await helper_host.host_war_automatically(
                    self,
                    ctx,
                    helper_host.AutomaticWarHost(
                        match=match,
                        player=player,
                        clan=clan_obj,
                        host=host,
                        clan_reservation=reservation,
                        side_reservation=side_reservation,
                        stored_start=stored_start,
                    ),
                )
                return

            match ctx:
                case ipy.SlashContext() if stored_start is not None:
                    assert slot is not None
                    reply = war_start.StoredWarStartReply(slot=slot, slot_instruction=slot_instruction)
                case ipy.SlashContext():
                    reply = war_start.SlashWarStartReply(slot_instruction=slot_instruction)
                case ipy.ComponentContext():
                    assert slot
                    reply = war_start.StoredWarStartReply(slot=slot, slot_instruction=slot_instruction)
                case unreachable:
                    assert_never(unreachable)

            try:
                started_message = await war_start.start_war(
                    self.bot,
                    ctx,
                    war_start.WarStart(
                        match=match,
                        player=player,
                        host=host,
                        clan=clan_obj,
                        coc_client=self.coc_client,
                        reply=reply,
                        stored_start=stored_start,
                    ),
                )
            except war_start.WarStartRefused as refusal:
                await ctx.send(str(refusal), ephemeral=True)
                return
            if not started_message:
                await ctx.send(
                    f"{ERROR_EMOJI} **{clan_obj.name}** is currently occupied.\n\n"
                    f"{await available_resource_clans_text()}",
                    ephemeral=True,
                )
        finally:
            if reservation:
                reservation.release()
            side_reservation.release()

    @war_group.subcommand(sub_cmd_name="start", sub_cmd_description="Start a war-style match instantly")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player to schedule match for",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1)
        ],
        required=True
    )
    @ipy.slash_option(
        name="clan",
        description="The clan that will be used for the match",
        opt_type=ipy.OptionType.STRING,
        choices=HOST_CLAN_CHOICES,
        required=True
    )
    async def match_war_start(self, ctx: ipy.SlashContext | ipy.ComponentContext, player: int,
                              clan: str, slot: str = None):
        await self._start_war(ctx, player, clan, slot=slot)

    @war_group.subcommand(sub_cmd_name="autostart", sub_cmd_description="Use Helper to host a war-style match")
    @ipy.max_concurrency(CHANNEL_USER_CONCURRENCY_BUCKET, 1)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player to schedule match for",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1)
        ],
        required=True
    )
    @ipy.slash_option(
        name="clan",
        description="Host clan; leave blank to let the bot choose",
        opt_type=ipy.OptionType.STRING,
        choices=HOST_CLAN_CHOICES,
        required=False,
    )
    @ipy.slash_option(
        name="district",
        description="Rerun one district after this side starts; leave blank to host all",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES,
        required=False,
    )
    @ipy.slash_option(
        name="sequential",
        description="Host all seven Final districts in one Helper job (on by default for Finals)",
        opt_type=ipy.OptionType.BOOLEAN,
        required=False,
    )
    async def match_war_autostart(self, ctx: ipy.SlashContext, player: int,
                                  clan: str | None = None,
                                  district: str | None = None, sequential: bool | None = None):
        await self._start_war(
            ctx,
            player,
            clan,
            automatic=True,
            district=district,
            sequential=sequential,
        )

    @ipy.component_callback(re.compile(r"^host_clan_select\|\w+\|\d+$"))
    @acknowledge_silently
    @coordinated_match_message
    async def host_clan_select(self, ctx: ipy.ComponentContext):
        _, token, index = ctx.custom_id.split("|")
        index = int(index)

        match = await Match.find_one(Match.token == token)

        if match is None:
            await edit_channel_message(ctx.message, components=utils.misc_utils.disable_components(*ctx.message.components))
            await reply_privately(ctx, f"{ERROR_EMOJI} Unable to fetch a valid match, the match has probably ended.")
            return

        if not await check_match_control(ctx, match, index):
            return
        expected = MatchMessageState.capture(match, index)
        if not match.is_war and not match.times[0]:
            await reply_privately(ctx, f"{ERROR_EMOJI} A live match has not been initiated.")
            return

        if (is_match_finished(match, player=index if match.is_war else None)
                or ctx.message.embeds[0].title == "**Match Ended**"):
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot set a clan for a match that has ended.")
            return
        if refusal := await open_run_refusal(match, index):
            await reply_privately(ctx, f"{ERROR_EMOJI} {refusal}")
            return

        if awaiting_scheduled_start(match, index):
            if not any(ctx.author.has_role(role) for role in LVL2_ROLES):
                await reply_privately(ctx, f"{ERROR_EMOJI} You do not have permission to interact with this component!")
                return
            if match.hosts[index] and str(ctx.author.id) != match.hosts[index]:
                await reply_privately(ctx, f"{ERROR_EMOJI} You are not the host of this match.")
                return
            clan = await self.coc_client.get_clan(ctx.values[0])
            if any(
                    (store := held_store(match.participants[side])) is not None and store.clan_tag != clan.tag
                    for side in ((index,) if match.is_war else (0, 1))
            ):
                await reply_privately(ctx, f"{ERROR_EMOJI} Select the clan that holds the stored bases.")
                return
            chosen = list(match.scheduled_host_clans)
            chosen[index] = clan.tag
            if not await update_match_control(match, expected, {"scheduled_host_clans": chosen}):
                await reject_outdated_match_control(ctx)
                return
            match.scheduled_host_clans = chosen
            embed = scheduled_thread_embed(match, index, ctx.message)
            set_fields(embed, THREAD_FIELDS, {"**Host Clan**": clan_value(clan)})
            await publish_saved_change(
                ctx, f"**{clan.name}** is the host clan.", match, expected, embed=embed, existing_message=ctx.message,
                components=start_components(match, index, show_clan_select=True, scheduled=True),
                replace_thread_controls=True,
            )
            return

        if (not match.is_war or match.hosts[index]) and str(ctx.author.id) != match.hosts[index]:
            await reply_privately(ctx, f"{ERROR_EMOJI} You are not the host of this match.")
            return

        # fetch clan and update only the changed field
        clan = await self.coc_client.get_clan(ctx.values[0])
        if not match.is_war and any(
                store.clan_tag != clan.tag for participant in match.participants
                if (store := held_store(participant)) is not None
        ):
            await reply_privately(ctx, f"{ERROR_EMOJI} Select the clan that holds the stored bases.")
            return
        reservation = await try_reserve_resource_clan(clan.tag)
        if not reservation or not await claim_resource_clan(
                reservation,
                match,
                index,
                player2_index=None if match.is_war else 1,
                allow_current_owner=True,
                expected_control=expected,
        ):
            await reply_privately(ctx, f"{ERROR_EMOJI} **{clan.name}** is currently occupied.\n\n"
                                       f"{await available_resource_clans_text()}")
            return

        embed = copy.deepcopy(ctx.message.embeds[0])
        set_fields(embed, THREAD_FIELDS, {"**Host Clan**": clan_value(clan)})
        # The select keeps showing the chosen clan, as the scheduled path's re-rendered select does.
        components = ctx.message.components
        for select in (component for row in components for component in row.components
                       if str(getattr(component, "custom_id", "")).startswith("host_clan_select|")):
            for option in select.options:
                option.default = option.value == clan.tag
        if not await publish_saved_change(
                ctx, f"**{clan.name}** is the host clan.", match, MatchMessageState.capture(match, index),
                embed=embed, existing_message=ctx.message, components=components, replace_thread_controls=True,
        ):
            return
        if not match.is_war:
            await live_start.publish_live_host_details(ctx, match, embed)

    @war_group.subcommand(sub_cmd_name="schedule", sub_cmd_description="Schedule a match for a specific player")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player to schedule match for",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1)
        ],
        required=True
    )
    @ipy.slash_option(
        name="timestamp",
        description="A Discord timestamp or a Unix timestamp",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def match_war_schedule(self, ctx: ipy.SlashContext, player: int, timestamp: str) -> None:
        await self._schedule_match(ctx, timestamp, player=player)

    @ipy.message_context_menu(name="Match War Schedule", scopes=GUILD_IDS)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    async def match_war_schedule_message(self, ctx: ipy.ContextMenuContext) -> None:
        await self._schedule_match(ctx, war_message=True)

    async def _schedule_war(self, ctx: ipy.InteractionContext, match: Match, player: int, ts: int) -> None:
        # determine embed title (Scheduled/Rescheduled)
        prev_ts = match.times[player]
        title = "**Match Scheduled**"
        if prev_ts and prev_ts != ts:
            title = "**Match Rescheduled**"

        # pick the player user for mention (from participants; fallback to command invoker)
        player_obj = await self.bot.fetch_user(match.participants[player].user_id)
        clan_tag = match.scheduled_host_clans[player] or match.host_clans[player]
        clan = await self.coc_client.get_clan(clan_tag) if clan_tag else None

        long_ts = ipy.Timestamp.fromtimestamp(ts).format(ipy.TimestampStyles.LongDateTime)
        relative_ts = ipy.Timestamp.fromtimestamp(ts).format(ipy.TimestampStyles.RelativeTime)

        embed = match_embed(title, THREAD_FIELDS, {"**Time**": f"{long_ts}\n{relative_ts}",
                                                   "**Host Clan**": clan_value(clan)}, color=embed_color())

        if is_final_match(match):
            try:
                match = await schedule_final_match(match, int(ts), player=player)
            except FinalError as error:
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        else:
            scheduled_times = list(match.scheduled_times)
            scheduled_times[player] = int(ts)
            await match.set({
                "is_war": True,
                f"hosts.{player}": None,
                f"times.{player}": int(ts),
                "scheduled_times": scheduled_times,
            })
            match.scheduled_times = scheduled_times
        match.is_war = True
        match.hosts[player] = None
        match.times[player] = int(ts)
        await append_helper_task(match.thread, match.participants[player].user_id, ts)
        await publish_match_message(
            ctx, match, MatchMessageState.capture(match, player), content=player_obj.mention, embed=embed,
            components=start_components(match, player, show_clan_select=True, scheduled=True),
        )

        await ctx.send(f"{SUCCESS_EMOJI} Match scheduled for {player_obj.mention} at {long_ts}.",
                       ephemeral=True)
        if is_final_match(match):
            await refresh_bracket(self.bot, match.final_id)

        # if both players have scheduled times, flip the channel name style
        if all(match.times):
            schedule_channel_name_edit(ctx.channel, "🔵")

    @ipy.component_callback(re.compile(rf"^{SCHEDULED_START}\|\w+\|[01]$"))
    @acknowledge_privately
    @coordinated_match_message
    async def scheduled_match_start(self, ctx: ipy.ComponentContext) -> None:
        if not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                           ephemeral=True)
            return
        _, token, side = ctx.custom_id.split("|")
        player = int(side)
        match = await Match.find_one(Match.token == token)
        if match is None or match.thread != str(ctx.channel.id):
            await ctx.send(f"{ERROR_EMOJI} This scheduled match is unavailable.", ephemeral=True)
            return
        if not await check_match_control(ctx, match, player):
            return
        if not awaiting_scheduled_start(match, player) or is_match_finished(match, player if match.is_war else None):
            await ctx.send(f"{ERROR_EMOJI} This match is no longer waiting to start.", ephemeral=True)
            return
        if match.hosts[player] and str(ctx.author.id) != match.hosts[player]:
            await ctx.send(f"{ERROR_EMOJI} You are not the host of this match.", ephemeral=True)
            return
        clan = match.scheduled_host_clans[player]
        if not clan:
            await ctx.send(f"{ERROR_EMOJI} Set the host clan before starting the match.", ephemeral=True)
            return
        if match.is_war:
            await self._start_war(ctx, player, clan, automatic=True)
        else:
            await self._start_live(ctx, LivePreflight(clan=clan, automatic=True, requested_by=str(ctx.author.id),
                                                      defer_response=False, sequential=None))

    @ipy.component_callback(re.compile(r"^match_abort\|\w+\|\w+$"))
    @acknowledge_privately
    async def abort_match_button(self, ctx: ipy.ComponentContext):
        _, token, index = ctx.custom_id.split("|")
        match = await Match.find_one(Match.token == token)
        if match is not None and (refusal := abort_permission_refusal(match, int(index), ctx.author)):
            await ctx.send(refusal, ephemeral=True)
            return
        # Asked before the match message lock: a waiting prompt must not hold up the thread's other controls.
        used = await confirm_prompt(
            ctx, "Are you sure that you would like to **abort** the match?\n\n*Note: you cannot undo this action.*",
            confirm_label="Abort",
        )
        if used is None:
            return

        async def report(outcome: str) -> None:
            await used.edit_origin(content=outcome, components=[])

        async with match_message_lock(ctx.channel.id):
            await self._abort_match_button(ctx, token, int(index), report, used.author)

    async def _abort_match_button(
            self, ctx: ipy.ComponentContext, token: str, index: int, report: Callable[[str], Awaitable[None]],
            actor: ipy.Member | ipy.User,
    ) -> None:
        """`actor` is the member as of the Confirm click, whose current roles and hosting decide the abort."""
        match = await Match.find_one(Match.token == token)
        if match is None:
            await edit_channel_message(ctx.message, components=utils.misc_utils.disable_components(*ctx.message.components))
            await report(f"{ERROR_EMOJI} Unable to fetch a valid match, the match has probably ended.")
            return

        if refusal := abort_permission_refusal(match, index, actor):
            await report(refusal)
            return

        if not match.is_war:
            if await check_match_control(ctx, match, index):
                await self._abort_live_match(ctx, match, report)
            else:
                await report(f"{ERROR_EMOJI} Nothing was aborted.")
            return

        if (is_match_finished(match, player=index)
                or ctx.message.embeds[0].title == "**Match Ended**"):
            await report(f"{ERROR_EMOJI} You cannot abort a match that has ended.")
            return
        if refusal := await open_run_refusal(match, index):
            await report(f"{ERROR_EMOJI} {refusal}")
            return

        abort = war_start.WarAbort(match=match, player=index, message=ctx.message, pause_scouting=True)
        aborted = await war_start.abort_war_start(ctx, abort)
        if not aborted:
            await report(f"{ERROR_EMOJI} The match changed before it could be aborted safely. Please contact an operator.")
            return

        await report(f"{SUCCESS_EMOJI} The match has been aborted.")

    @ipy.component_callback(re.compile(r"^match_host\|\w+\|\w+$"))
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ignore_repeated_clicks
    @acknowledge_silently
    @coordinated_match_message
    async def host_match_button(self, ctx: ipy.ComponentContext):
        _, token, index = ctx.custom_id.split("|")
        index = int(index)

        # fetch the match by token
        match = await Match.find_one(Match.token == token)
        if match is None:
            await edit_channel_message(ctx.message, components=utils.misc_utils.disable_components(*ctx.message.components))
            await reply_privately(ctx, f"{ERROR_EMOJI} Unable to fetch a valid match, the match has probably ended.")
            return

        if not await check_match_control(ctx, match, index):
            return

        # disallow hosting own match
        participants = (match.participants[index],) if match.is_war else match.participants
        if str(ctx.author.id) in {participant.user_id for participant in participants}:
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot host your own matches.")
            return

        if not match.is_war and not match.times[0]:
            await reply_privately(ctx, f"{ERROR_EMOJI} A live match has not been initiated.")
            return
        if (is_match_finished(match, player=index if match.is_war else None)
                or ctx.message.embeds[0].title == "**Match Ended**"):
            await reply_privately(ctx, f"{ERROR_EMOJI} You cannot host a match that has ended.")
            return
        if refusal := await open_run_refusal(match, index):
            await reply_privately(ctx, f"{ERROR_EMOJI} {refusal}")
            return

        host_id = str(ctx.author.id)
        updates = {f"hosts.{index}": host_id}
        if not match.is_war and match.hosts[1]:
            updates["hosts.1"] = host_id
        if not await update_match_control(match, MatchMessageState.capture(match, index), updates):
            await reject_outdated_match_control(ctx)
            return
        match.hosts[index] = host_id
        if "hosts.1" in updates:
            match.hosts[1] = host_id

        scheduled = awaiting_scheduled_start(match, index)
        embed = (scheduled_thread_embed(match, index, ctx.message) if scheduled
                 else copy.deepcopy(ctx.message.embeds[0]))
        set_fields(embed, THREAD_FIELDS, {"**Host**": host_value(ctx.author, ctx.author.id)})
        if not await publish_saved_change(
                ctx, "You are the host of this match.", match, MatchMessageState.capture(match, index), embed=embed,
                existing_message=ctx.message,
                components=start_components(match, index, show_clan_select=True, scheduled=True) if scheduled else None,
                replace_thread_controls=scheduled,
        ):
            return
        if not match.is_war and not await live_start.publish_live_host_details(ctx, match, embed):
            return

        if not scheduled and (not match.is_war or all(match.hosts)):
            schedule_channel_name_edit(ctx.channel, "🟢")

    @base.subcommand(sub_cmd_name="abort", sub_cmd_description="Abort a live match")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @acknowledge_privately
    @coordinated_match_message
    async def match_abort(self, ctx: ipy.SlashContext):
        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if match is None:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True
            )
            return

        if not await check_current_match(ctx, match):
            return

        async def report(outcome: str) -> None:
            await ctx.send(outcome, ephemeral=True)

        await self._abort_live_match(ctx, match, report)

    async def _abort_live_match(
            self, ctx: ipy.SlashContext | ipy.ComponentContext, match: Match, report: Callable[[str], Awaitable[None]],
    ) -> None:
        if is_match_finished(match):
            await report(f"{ERROR_EMOJI} The match has already finished.")
            return

        if refusal := await open_run_refusal(match):
            await report(f"{ERROR_EMOJI} {refusal}")
            return

        if match.is_war or not match.times[0]:
            await report(f"{ERROR_EMOJI} A live match has not been initiated.")
            return

        # only the assigned host(s) can abort (mirrors "you are not the host")
        if match.hosts and any(match.hosts):
            if str(ctx.author.id) not in {h for h in match.hosts if h}:
                await report(f"{ERROR_EMOJI} You are not the host of this match.")
                return
        elif isinstance(ctx, ipy.ComponentContext) and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await report(f"{ERROR_EMOJI} You are not the host of this match.")
            return

        # disallow abort if any result already stored for either player
        p0 = match.participants[0].result
        p1 = match.participants[1].result
        has_results = any(p0) or any(p1)
        if has_results:
            await report(f"{ERROR_EMOJI} You cannot abort a match that already has a stored result.")
            return

        old_msg = None
        if isinstance(ctx, ipy.ComponentContext):
            old_msg = ctx.message
        elif match.old_msgs and match.old_msgs[0]:
            old_msg = await ctx.channel.fetch_message(match.old_msgs[0])
        aborted = await live_start.abort_live_start(
            ctx,
            live_start.LiveAbort(match=match, message=old_msg, pause_scouting=True),
        )
        if not aborted:
            await report(f"{ERROR_EMOJI} The match changed before it could be aborted safely. Please contact an operator.")
            return
        await report(f"{SUCCESS_EMOJI} The match has been aborted.")

    @base.subcommand(sub_cmd_name="start", sub_cmd_description="Start a live match instantly")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="clan",
        description="The clan that will be used for the match",
        opt_type=ipy.OptionType.STRING,
        choices=HOST_CLAN_CHOICES,
        required=True
    )
    async def match_start(self, ctx: ipy.SlashContext, clan: str):
        await self._start_live(
            ctx,
            LivePreflight(clan=clan, automatic=False),
        )

    @base.subcommand(sub_cmd_name="autostart", sub_cmd_description="Use Helper to host a live match")
    @ipy.max_concurrency(CHANNEL_USER_CONCURRENCY_BUCKET, 1)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="clan",
        description="Host clan; leave blank to let the bot choose",
        opt_type=ipy.OptionType.STRING,
        choices=HOST_CLAN_CHOICES,
        required=False,
    )
    @ipy.slash_option(
        name="district",
        description="Rerun one district after the match starts; leave blank to host all",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES,
        required=False,
    )
    @ipy.slash_option(
        name="sequential",
        description="Host all seven Final districts in one Helper job (on by default for Finals)",
        opt_type=ipy.OptionType.BOOLEAN,
        required=False,
    )
    @ipy.slash_option(
        name="attacks_first",
        description="Sequential only: post this player's challenge first; leave blank to post both together",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1),
        ],
        required=False,
    )
    async def match_autostart(
            self,
            ctx: ipy.SlashContext,
            clan: str | None = None,
            district: str | None = None,
            sequential: bool | None = None,
            attacks_first: int | None = None,
    ) -> None:
        await self._start_live(
            ctx,
            LivePreflight(
                clan=clan,
                automatic=True,
                requested_by=str(ctx.author.id),
                district=district,
                sequential=sequential,
                attacks_first=attacks_first,
            ),
        )

    async def _host_live_district(
            self,
            ctx: ipy.SlashContext | ipy.ComponentContext,
            request: LivePreflight,
            match: Match,
    ) -> None:
        district = request.district
        assert district is not None
        assert request.requested_by is not None
        if not request.automatic or match.is_war:
            await ctx.send(f"{ERROR_EMOJI} This is not a live match.", ephemeral=True)
            return
        host_clan_tag = started_host_clan_tag(match, 0)
        if host_clan_tag is None:
            await ctx.send(
                f"{ERROR_EMOJI} You can only select a district after the live match has started.",
                ephemeral=True,
            )
            return
        if match_district_index(match, district) is None:
            await ctx.send(
                f"{ERROR_EMOJI} **{district}** is not one of this match's districts.",
                ephemeral=True,
            )
            return
        if request.clan is not None and request.clan != host_clan_tag:
            await ctx.send(
                f"{ERROR_EMOJI} This match is hosted in **{await resource_clan_name(host_clan_tag)}**. "
                "Select that clan for a district rerun.",
                ephemeral=True,
            )
            return

        player1_id = match.participants[0].user_id
        player2_id = match.participants[1].user_id
        player1 = await Player.find_one(Player.user_id == str(player1_id))
        player2 = await Player.find_one(Player.user_id == str(player2_id))
        if player1 is None or player2 is None:
            await ctx.send(f"{ERROR_EMOJI} Both players must be registered for Helper hosting.", ephemeral=True)
            return

        side0 = await try_reserve_resource_match_side(str(match.token), 0)
        if side0 is None:
            await ctx.send(
                f"{ERROR_EMOJI} A Helper job is already running for this match.",
                ephemeral=True,
            )
            return
        side1 = await try_reserve_resource_match_side(str(match.token), 1)
        if side1 is None:
            side0.release()
            await ctx.send(
                f"{ERROR_EMOJI} A Helper job is already running for this match.",
                ephemeral=True,
            )
            return
        try:
            clan = await self.coc_client.get_clan(host_clan_tag)
            await helper_live.host_live_district_automatically(
                self,
                ctx,
                helper_live.AutomaticLiveDistrictHost(
                    match=match,
                    clan=clan,
                    player1_tag=player1.tag,
                    player2_tag=player2.tag,
                    district=district,
                    requested_by=request.requested_by,
                    public_progress=request.public_progress,
                    allow_opponent_cancel=request.allow_opponent_cancel,
                ),
            )
        finally:
            side1.release()
            side0.release()

    async def _start_live(
            self,
            ctx: ipy.SlashContext | ipy.ComponentContext,
            request: LivePreflight,
    ) -> None:
        if request.defer_response:
            await ctx.defer(ephemeral=True)

        host = request.host
        if not host:
            host = ctx.author

        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if match is None:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use "
                           f"this command in a 1v1 thread!", ephemeral=True)
            return

        if not await check_current_match(ctx, match):
            return
        if is_match_finished(match):
            await ctx.send(f"{ERROR_EMOJI} The match has already finished.", ephemeral=True)
            return

        if refusal := await open_run_refusal(match):
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return
        if request.sequential is None:
            request = replace(request, sequential=request.automatic and request.district is None
                              and is_final_match(match))
        if request.sequential and (request.district is not None or not is_final_match(match)):
            await ctx.send(f"{ERROR_EMOJI} Sequential hosting plays all seven districts of a Final match. "
                           "Leave `district` blank.", ephemeral=True)
            return
        if request.attacks_first is not None and not request.sequential:
            await ctx.send(f"{ERROR_EMOJI} `attacks_first` only applies to sequential hosting.", ephemeral=True)
            return

        if request.district is not None:
            await self._host_live_district(ctx, request, match)
            return

        try:
            await check_final_start(match, None)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return

        # disallow if a war-style match already initiated for one side
        if match.is_war and any(match.times or []):
            await ctx.send(f"{ERROR_EMOJI} A war-style match is already initiated for one of the players.",
                           ephemeral=True)
            return

        if hosting_started(match):
            await ctx.send(f"{ERROR_EMOJI} This match has already started.", ephemeral=True)
            return
        token = str(match.token)
        if any(is_resource_match_side_locked(token, side) for side in (0, 1)):
            await ctx.send(f"{ERROR_EMOJI} This match is already being started.", ephemeral=True)
            return

        if request.automatic:
            reservation_id = ready_live_reservation_id(match, request.stored_reservation_id)
            if request.stored_reservation_id and reservation_id is None:
                await ctx.send(f"{ERROR_EMOJI} The stored live bases are no longer ready.", ephemeral=True)
                return
            if reservation_id:
                stored_clan = live_stores(match, reservation_id)[0][1].clan_tag
                if request.clan is not None and request.clan != stored_clan:
                    await ctx.send(
                        f"{ERROR_EMOJI} Both players' bases are stored in **{await resource_clan_name(stored_clan)}**. "
                        "Start the match in that clan.", ephemeral=True,
                    )
                    return
                request = replace(request, clan=stored_clan, stored_reservation_id=reservation_id)

        # host cannot be one of the two players
        player1_id = match.participants[0].user_id
        player2_id = match.participants[1].user_id
        if str(host.id) in {str(player1_id), str(player2_id)} and str(host.id) != str(self.bot.owner.id):
            await ctx.send(f"{ERROR_EMOJI} The players themselves cannot be the host.", ephemeral=True)
            return

        # player account checks
        p1_doc = await Player.find_one(Player.user_id == str(player1_id))
        p2_doc = await Player.find_one(Player.user_id == str(player2_id))

        player1_acc = await self.coc_client.get_player(p1_doc.tag)
        if player1_acc.town_hall >= 6:
            await ctx.send(f"{ERROR_EMOJI} <@{player1_id}>'s account is above TH6, which enables scouting traps "
                           f"from the FC preview. Please ask the player to change his account to a TH3!",
                           ephemeral=True)
            return

        stored_start = None
        if is_raid_weekend() and int(self.bot.user.id) == BOT_ID:
            if request.automatic and request.stored_reservation_id is None:
                await ctx.send(f"{ERROR_EMOJI} You cannot start a live match during the raid weekend.", ephemeral=True)
                return
            if not request.automatic:
                stored_clan = shared_store_clan(match)
                if stored_clan is None:
                    await ctx.send(
                        f"{ERROR_EMOJI} During raid weekend, `/match start` requires both players' bases "
                        "to be ready in separate slots in the same clan.", ephemeral=True,
                    )
                    return
                if request.clan != stored_clan:
                    await ctx.send(
                        f"{ERROR_EMOJI} Both players' bases are stored in **{await resource_clan_name(stored_clan)}**. "
                        "Start the match in that clan.", ephemeral=True,
                    )
                    return
                stored_start = StoredStartState.capture_stores(match, (0, 1))

        player2_acc = await self.coc_client.get_player(p2_doc.tag)
        if player2_acc.town_hall >= 6:
            await ctx.send(f"{ERROR_EMOJI} <@{player2_id}>'s account is above TH6, which enables scouting traps "
                           f"from the FC preview. Please ask the player to change his account to a TH3!",
                           ephemeral=True)
            return

        clan_tag = request.clan
        reservations = None
        if clan_tag is None:
            tags = await available_autostart_clans(self.bot, live=True, preferred=match.scheduled_host_clans[0])
            if not tags:
                await ctx.send(f"{ERROR_EMOJI} No Helper clans are available for this live match.", ephemeral=True)
                return
            outcome = await live_start.reserve_live_start(token, *tags)
            match outcome:
                case live_reservations.LiveStartReservations() as reservations:
                    clan_tag = reservations.clan.clan_tag
                case live_reservations.LiveReservationsBusy():
                    await ctx.send(f"{ERROR_EMOJI} This match is already being started.", ephemeral=True)
                    return
                case live_reservations.LiveReservationsClanUnavailable():
                    await ctx.send(f"{ERROR_EMOJI} No Helper clans are available for this live match.", ephemeral=True)
                    return
                case unreachable:
                    assert_never(unreachable)

        try:
            clan_obj = await self.coc_client.get_clan(clan_tag)
            if ((reservations is None and is_resource_clan_locked(clan_obj.tag))
                    or not await is_clan_available(clan_obj.tag)):
                if reservations is None and any(is_resource_match_side_locked(token, side) for side in (0, 1)):
                    await ctx.send(f"{ERROR_EMOJI} This match is already being started.", ephemeral=True)
                    return
                alternatives = ""
                if request.stored_reservation_id is None:
                    alternatives = f"\n\n{await available_resource_clans_text()}"
                await ctx.send(f"{ERROR_EMOJI} **{clan_obj.name}** is currently occupied.{alternatives}", ephemeral=True)
                return
            if request.automatic:
                assert request.requested_by is not None
                automatic_host = helper_live.AutomaticLiveHost(
                    match=match,
                    clan=clan_obj,
                    host=host,
                    player1=player1_acc,
                    player2=player2_acc,
                    player1_elo=p1_doc.elo,
                    player2_elo=p2_doc.elo,
                    requested_by=request.requested_by,
                    public_progress=request.public_progress,
                    allow_opponent_cancel=request.allow_opponent_cancel,
                    stored_reservation_id=request.stored_reservation_id,
                    attacks_first=request.attacks_first,
                    reservations=reservations,
                )
                if request.sequential:
                    await sequential_service.host_live_sequentially(self.bot, ctx, automatic_host)
                else:
                    await helper_live.host_live_automatically(self, ctx, automatic_host)
                return
        finally:
            if reservations is not None:
                reservations.release()
        if stored_start is None:
            available_slots, slot_owners = await get_start_base_store_slot_availability(
                clan_obj.tag, match.thread, bot=self.bot,
            )
        else:
            available_slots, slot_owners = [store.slot for _, store in stored_start.stores], {}
        if not available_slots:
            await ctx.send(
                construct_occupied_slots_error(clan_obj.tag, clan_obj.name, slot_owners),
                ephemeral=True,
            )
            return
        slot_instruction = construct_start_slot_instruction(available_slots, clan_obj.name)
        if stored_start is not None:
            slot_instruction = "\n" + "\n".join(
                f"Player {player + 1} attacks the bases in **{store.slot}** in **{clan_obj.name}**."
                for player, store in stored_start.stores
            )
        reply = live_start.ManualLiveStartReply(slot_instruction=slot_instruction, stored=stored_start is not None)
        request = live_start.LiveStart(
            match=match,
            host=host,
            clan=clan_obj,
            player1=player1_acc,
            player2=player2_acc,
            player1_elo=p1_doc.elo,
            player2_elo=p2_doc.elo,
            reply=reply,
            stored_start=stored_start,
        )
        outcome = await live_start.start_live_match(self.bot, ctx, request)
        match outcome:
            case live_start.LiveStartSucceeded():
                return
            case live_start.LiveStartBusy():
                await ctx.send(f"{ERROR_EMOJI} The match changed before hosting could start.", ephemeral=True)
            case live_start.LiveStartRefused():
                return
            case live_start.LiveStartClanUnavailable():
                await ctx.send(
                    f"{ERROR_EMOJI} **{clan_obj.name}** is currently occupied.\n\n"
                    f"{await available_resource_clans_text()}",
                    ephemeral=True,
                )
            case unreachable:
                assert_never(unreachable)

    @base.subcommand(sub_cmd_name="schedule", sub_cmd_description="Schedule a live match")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="timestamp",
        description="A Discord timestamp or a Unix timestamp",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def match_schedule(self, ctx: ipy.SlashContext, timestamp: str) -> None:
        await self._schedule_match(ctx, timestamp)

    @ipy.message_context_menu(name="Match Schedule", scopes=GUILD_IDS)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    async def match_schedule_message(self, ctx: ipy.ContextMenuContext) -> None:
        await self._schedule_match(ctx)

    @acknowledge_privately
    @coordinated_match_message
    async def _schedule_match(self, ctx: ipy.SlashContext | ipy.ContextMenuContext, timestamp: str = "",
                              *, player: int | None = None, war_message: bool = False) -> None:
        message_author = None
        if isinstance(ctx, ipy.ContextMenuContext):
            message = ctx.target
            if not isinstance(message, ipy.Message):
                await ctx.send(f"{ERROR_EMOJI} The selected message is unavailable.", ephemeral=True)
                return
            if war_message:
                message_author = str(message.author.id)
            ts = future_schedule_timestamp(message.content or "", time(), from_message=True)
            invalid_time = "This message has no future Discord timestamp."
        else:
            ts = future_schedule_timestamp(timestamp, time())
            invalid_time = "Enter a future Discord timestamp or Unix timestamp."

        if ts is None:
            await ctx.send(f"{ERROR_EMOJI} {invalid_time}", ephemeral=True)
            return

        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if match is None:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use "
                           f"this command in a 1v1 thread!", ephemeral=True)
            return

        if not await check_current_match(ctx, match):
            return

        if message_author is not None:
            player = next((side for side, participant in enumerate(match.participants[:2])
                           if participant.user_id == message_author), None)
            if player is None:
                await ctx.send(f"{ERROR_EMOJI} The message author must be a player in this match.", ephemeral=True)
                return

        if is_match_finished(match, player=player):
            suffix = "." if player is None else f" for <@{match.participants[player].user_id}>."
            await ctx.send(f"{ERROR_EMOJI} The match has already finished{suffix}", ephemeral=True)
            return

        if match.is_war != (player is not None) and any(match.times or []):
            refusal = ("A war-style match is already initiated for one of the players." if match.is_war
                       else "A live match is already initiated.")
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return

        index = 0 if player is None else player
        if (not is_final_match(match) and match.match_stake_closed and match.times[index] is not None
                and match.host_clans[index] and hosting_started(match, index)):
            await ctx.send(f"{ERROR_EMOJI} Hosting has already started.", ephemeral=True)
            return

        if player is None:
            await self._schedule_live(ctx, match, ts)
        else:
            await self._schedule_war(ctx, match, player, ts)

    async def _schedule_live(self, ctx: ipy.InteractionContext, match: Match, ts: int) -> None:
        prev_time = next((t for t in (match.times or []) if t), None)
        title = "**Match Scheduled**" if (prev_time is None or prev_time == ts) else "**Match Rescheduled**"

        if is_final_match(match):
            try:
                match = await schedule_final_match(match, int(ts))
            except FinalError as error:
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        else:
            await match.set({
                "is_war": False,
                "times.0": int(ts),
                "times.1": int(ts),
                "scheduled_times": [int(ts), int(ts)],
            })
            match.scheduled_times = [int(ts), int(ts)]
        match.is_war = False
        match.times = [int(ts), int(ts)]

        # resolve host (if already chosen) and host clan (if set)
        host_id = next((h for h in match.hosts if h), None)
        host_user = await self.bot.fetch_user(int(host_id)) if host_id else None

        clan_tag = match.scheduled_host_clans[0] or match.host_clans[0] or match.host_clans[1]
        clan = await self.coc_client.get_clan(clan_tag) if clan_tag else None

        long_ts = ipy.Timestamp.fromtimestamp(ts).format(ipy.TimestampStyles.LongDateTime)
        relative_ts = ipy.Timestamp.fromtimestamp(ts).format(ipy.TimestampStyles.RelativeTime)

        p1_id = int(match.participants[0].user_id)
        p2_id = int(match.participants[1].user_id)

        embed = match_embed(title, THREAD_FIELDS, {"**Time**": f"{long_ts}\n{relative_ts}",
                                                   "**Host**": host_value(host_user, host_id),
                                                   "**Host Clan**": clan_value(clan)}, color=embed_color())

        await append_helper_task(match.thread, match.participants[0].user_id, ts)
        await append_helper_task(match.thread, match.participants[1].user_id, ts)
        await publish_match_message(
            ctx, match, MatchMessageState.capture(match, 0), content=f"<@{p1_id}>\n<@{p2_id}>", embed=embed,
            components=start_components(match, 0, show_clan_select=True, scheduled=True),
        )

        if not is_final_match(match):  # A Final match is announced only when it starts.
            channel = await self.bot.fetch_channel(MATCH_CHANNEL)
            guild = await member_guild(ctx)
            members = await asyncio.gather(guild.fetch_member(p1_id), guild.fetch_member(p2_id))
            player1_name, player2_name = await match_player_links(match, members)
            public_embed = announcement_embed(
                title, players=f"{player1_name} vs. {player2_name}", host=host_value(host_user, host_id),
                time=f"{long_ts}\n{relative_ts}",
                host_clan=clan_value(clan), color=embed_color(),
            )
            if match.msg:
                pub = await channel.fetch_message(int(match.msg))
                await publish_match_message(
                    ctx, match, MatchMessageState.capture(match, 0), embed=public_embed,
                    existing_message=pub, public_channel=channel,
                )
            else:
                await publish_match_message(
                    ctx, match, MatchMessageState.capture(match, 0), embed=public_embed,
                    content=await choose_tip(), public_channel=channel,
                )

        await ctx.send(f"{SUCCESS_EMOJI} Match scheduled for {long_ts}.", ephemeral=True)
        if is_final_match(match):
            await refresh_bracket(self.bot, match.final_id)

        schedule_channel_name_edit(ctx.channel, "🔵")

    @ipy.Task.create(ipy.CronTrigger(cron="0 7 * * 4"))  # triggers 7:00 AM every Thursday UTC
    async def raid_weekend_start_notify(self):
        matches = await Match.find().to_list()
        for match in matches:
            # Final players cannot store their own bases, so the reminder is for ordinary matches only.
            if not match.thread or is_final_match(match):
                continue

            # skip if match has ended
            if is_match_finished(match):
                continue

            try:
                thread = await self.bot.fetch_channel(match.thread)
            except ipy.errors.HTTPException:
                logging.exception("Unable to fetch thread %s for raid weekend reminder", match.thread)
                continue
            if not thread or "🔴" in getattr(thread, "name", ""):
                continue

            for participant in match.participants:
                # skip if opponent bases are already stored
                if participant.opponent_bases_stored:
                    continue

                # skip if all results already recorded
                if all(participant.result):
                    continue

                try:
                    await thread.send(
                        f"<@{participant.user_id}>, raid weekend is starting soon! "
                        f"To play during the raid weekend, please inform the helpers to store bases for you."
                    )
                except ipy.errors.HTTPException:
                    logging.exception(
                        "Unable to send raid weekend reminder to user %s in thread %s",
                        participant.user_id, match.thread,
                    )
