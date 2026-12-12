# noqa: SIZE_OK - start, watch, cancel, continue and recover share one run lifecycle
import asyncio
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import assert_never
from weakref import WeakValueDictionary

import aiohttp
import anyio
import interactions as ipy
from beanie import PydanticObjectId
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError, PyMongoError

import elo_bot.features.hosting.live.eligibility as live_eligibility
import elo_bot.features.hosting.live.live_reservations as live_reservations
import elo_bot.features.hosting.live.live_start as live_start
import elo_bot.features.hosting.war.war_start as war_start
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.discord.files import memory_file
from elo_bot.discord.pagination import clamp_page, parse_page_number
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.config.settings import HELPER_API_BASE_URL, HELPER_API_KEY
from elo_bot.core.finals import FINAL_DISTRICTS, FinalError, FinalState
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import EloFinal, Match, Player
from elo_bot.db.chat_reset_models import ClanChatReset
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun, SequentialRunEvent
from elo_bot.features.base_store.live import live_pair_ready, live_stores
from elo_bot.features.base_store.publication import BaseStoreMessageConflict
from elo_bot.features.finals.scoreboard import refresh_live_scoreboard
from elo_bot.features.hosting.live.helper_live import (
    AutomaticLiveHost,
    parse_paired_live_bases,
    unpaired_bases_message,
)
from elo_bot.features.hosting import chat_reset
from elo_bot.features.hosting.sequential import ui
from elo_bot.features.hosting.sequential.replay import open_replay, replay_scores, validate_replay_retry
from elo_bot.features.hosting.sequential.policy import (
    HELPER_CLOCK_SKEW_SECONDS,
    HELPER_DISTRICT_NAMES,
    LIST_PAGE_SIZE,
    MAX_POLL_BACKOFF_SECONDS,
    POLL_INTERVAL_SECONDS,
    PROMPT_TIMEOUT_SECONDS,
    TERMINAL_CLEANUP_RETRY_SECONDS,
)
from elo_bot.features.hosting.sequential.runs import (
    close_run,
    event_push,
    is_tracked,
    latest_run,
    match_runs,
    open_regular_run,
    original_run,
    played_district_codes,
    record_event,
    remaining_districts,
    result_sides,
    run_result,
    transition,
)
from elo_bot.features.hosting.sequential.scores import store_replay_scores, store_verified_scores
from elo_bot.features.hosting.war.helper_host import AutomaticWarHost
from elo_bot.features.hosting.war.helper_slot import get_available_helper_slot
from elo_bot.features.hosting.war.result_store import complete_stored_results
from elo_bot.features.matches import attack_bases, resources
from elo_bot.features.matches.timing import hosting_started
from elo_bot.integrations.helper_api import (
    HELPER_SEQUENTIAL_RESERVATION_PREFIX,
    HelperJobCreateAcceptedInvalid,
    HelperJobCreateConflict,
    HelperJobCreated,
    HelperJobCreateOutcome,
    HelperJobCreateRejected,
    HelperJobCreateUnavailable,
    HelperJobNotFound,
    HelperSequentialClient,
    HelperSequentialJob,
    HelperSequentialJobCreateRequest,
    HelperSequentialLiveOnStoredPayload,
    HelperSequentialLivePayload,
    HelperSequentialResult,
    HelperSequentialWarPayload,
    HelperTrackingFailure,
)

TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
_WATCHERS: dict[PydanticObjectId, asyncio.Task[None]] = {}
_RUN_LOCKS: WeakValueDictionary[PydanticObjectId, anyio.Lock] = WeakValueDictionary()
# The progress view each run's message last showed, so a poll that changed nothing costs no edit.
_PROGRESS_SHOWN: dict[PydanticObjectId, str] = {}


class TerminalCleanupPending(RuntimeError):
    """A confirmed remote end whose local idempotent effects have not completed."""


CLEANUP_ABANDONED_REASON = "Helper stopped, but match cleanup could not finish. Ask a manager to check this match."


class _FinalStateProjection(BaseModel):
    state: FinalState = "REGISTRATION"


@dataclass(frozen=True, slots=True)
class LaunchRequest:
    match: Match
    side: int
    player_tags: list[str]
    request: HelperSequentialJobCreateRequest
    districts: list[str]
    start_message_id: int | None
    previous_run_id: PydanticObjectId | None = None
    replay_source: HelperSequentialRun | None = None
    replay_baseline: dict[str, list[str | None]] | None = None


def helper_client() -> HelperSequentialClient:
    return HelperSequentialClient(HELPER_API_BASE_URL, HELPER_API_KEY)


def helper_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))


def is_staff(user: ipy.Member) -> bool:
    return any(user.has_role(role) for role in LVL2_ROLES)


def match_side(match: Match, player: int | None) -> int | None:
    return player if match.is_war else LIVE_SIDE


async def clan_refusal(clan_tag: str) -> str | None:
    if await HelperSequentialRun.find_one({
        "host_clan_tag": clan_tag, "$or": [{"open": True}, {"terminal_cleanup": {"$ne": None}}],
    }) is None:
        return None
    return (f"{ERROR_EMOJI} Helper is already hosting a sequential match in this clan. "
            "Choose another clan or wait for that run to finish.")


async def host_war_sequentially(bot: ipy.Client, ctx: ipy.SlashContext | ipy.ComponentContext,
                                host: AutomaticWarHost) -> None:
    if refusal := await clan_refusal(host.clan.tag):
        await ctx.send(refusal, ephemeral=True)
        return
    match_doc = host.match
    opponent = 1 - host.player
    player_doc = await Player.find_one(Player.user_id == match_doc.participants[host.player].user_id)
    if player_doc is None:
        await ctx.send(f"{ERROR_EMOJI} Player not found in database.", ephemeral=True)
        return
    if host.stored_start is not None:
        store = host.stored_start.stores[0][1]
        if store.clan_tag != host.clan.tag:
            await ctx.send(f"{ERROR_EMOJI} The stored bases do not match this start request.", ephemeral=True)
            return
        payload = HelperSequentialWarPayload(
            host_clan_tag=store.clan_tag, base_source="stored", player_tag=player_doc.tag,
            districts=list(FINAL_DISTRICTS), slot=1 if store.slot == "Slot 1" else 2, remove_bases_after=False,
        )
    else:
        slot = await get_available_helper_slot(host.clan.tag, bot=bot)
        if slot is None:
            await ctx.send(f"{ERROR_EMOJI} There are no empty base slots in **{host.clan.name}**.", ephemeral=True)
            return
        player_user = await bot.fetch_user(match_doc.participants[host.player].user_id)
        opponent_user = await bot.fetch_user(match_doc.participants[opponent].user_id)
        match_doc = await attack_bases.choose_bases(match_doc.token, player_user, opponent_user,
                                                    return_match_data=True)
        if refusal := attack_bases.missing_bases_message(match_doc, (opponent,)):
            await ctx.send(refusal, ephemeral=True)
            return
        links = [base.link for base in match_doc.participants[opponent].bases]
        opponent_tag = None
        if host.clan.tag == match_doc.host_clans[opponent]:
            opponent_player = await Player.find_one(Player.user_id == match_doc.participants[opponent].user_id)
            opponent_tag = opponent_player.tag
        payload = HelperSequentialWarPayload(
            host_clan_tag=host.clan.tag, base_source="links", player_tag=player_doc.tag, base_links=links,
            slot=slot, opponent_player_tag=opponent_tag, kick_opponent=True if opponent_tag else None,
        )
    request = HelperSequentialJobCreateRequest(
        job_type="host_sequential_war_match", requested_by=str(ctx.author.id), payload=payload,
    )
    try:
        started_message = await war_start.start_war(bot, ctx, war_start.WarStart(
            match=match_doc, player=host.player, host=host.host, clan=host.clan, coc_client=bot.coc_client,
            reply=war_start.SelfHostedWarStartReply(), clan_reservation=host.clan_reservation,
            side_reservation=host.side_reservation, stored_start=host.stored_start,
        ))
    except war_start.WarStartRefused as refusal:
        await ctx.send(str(refusal), ephemeral=True)
        return
    if not started_message:
        await ctx.send(f"{ERROR_EMOJI} **{host.clan.name}** is currently occupied.\n\n"
                       f"{await resources.available_resource_clans_text()}", ephemeral=True)
        return
    await launch_run(bot, ctx, LaunchRequest(
        match=match_doc, side=host.player, player_tags=[player_doc.tag], request=request,
        districts=list(FINAL_DISTRICTS), start_message_id=int(started_message.id),
    ))


async def host_live_sequentially(bot: ipy.Client, ctx: ipy.SlashContext | ipy.ComponentContext,
                                 host: AutomaticLiveHost) -> None:
    if refusal := await clan_refusal(host.clan.tag):
        await ctx.send(refusal, ephemeral=True)
        return
    # Helper's attacks_first takes the tag of the player whose challenge goes first; omitted posts both together.
    first_attacker = None if host.attacks_first is None else (host.player1, host.player2)[host.attacks_first].tag
    reservation_outcome = host.reservations or await live_start.reserve_live_start(
        str(host.match.token), host.clan.tag,
    )
    match reservation_outcome:
        case live_reservations.LiveStartReservations() as reservations:
            pass
        case live_reservations.LiveReservationsBusy():
            await ctx.send(f"{ERROR_EMOJI} This match is already being started.", ephemeral=True)
            return
        case live_reservations.LiveReservationsClanUnavailable():
            await ctx.send(f"{ERROR_EMOJI} **{host.clan.name}** is currently occupied.\n\n"
                           f"{await resources.available_resource_clans_text()}", ephemeral=True)
            return
        case unreachable:
            assert_never(unreachable)
    try:
        if host.stored_reservation_id is None:
            if not await live_eligibility.clan_has_all_base_store_slots(host.clan.tag, bot=bot):
                await ctx.send(f"{ERROR_EMOJI} Both base slots in **{host.clan.name}** must be available "
                               "for a live match.", ephemeral=True)
                return
            player1_user = await bot.fetch_user(host.match.participants[0].user_id)
            player2_user = await bot.fetch_user(host.match.participants[1].user_id)
            await attack_bases.choose_bases(str(host.match.token), player1_user, player2_user, return_match_data=True)
            await attack_bases.choose_bases(str(host.match.token), player2_user, player1_user, return_match_data=True)
        match_doc = await Match.find_one({"token": str(host.match.token)})
        if match_doc is None or is_match_finished(match_doc) or hosting_started(match_doc):
            await ctx.send(f"{ERROR_EMOJI} This match is already being started or has finished.", ephemeral=True)
            return
        if host.stored_reservation_id:
            if (not live_pair_ready(match_doc, host.stored_reservation_id)
                    or live_stores(match_doc, host.stored_reservation_id)[0][1].clan_tag != host.clan.tag):
                await ctx.send(f"{ERROR_EMOJI} The stored live bases changed or are no longer ready.",
                               ephemeral=True)
                return
            job_type = "host_sequential_live_match_on_stored"
            payload = HelperSequentialLiveOnStoredPayload(
                host_clan_tag=host.clan.tag, player_1_tag=host.player1.tag,
                player_2_tag=host.player2.tag, districts=list(FINAL_DISTRICTS), remove_bases_after=False,
                attacks_first=first_attacker,
            )
        else:
            paired = parse_paired_live_bases(match_doc)
            if paired is None:
                await ctx.send(unpaired_bases_message(match_doc), ephemeral=True)
                return
            job_type = "host_sequential_live_match"
            payload = HelperSequentialLivePayload(
                host_clan_tag=host.clan.tag, player_1_tag=host.player1.tag,
                player_2_tag=host.player2.tag, base_links_for_player_1=paired.for_player1,
                base_links_for_player_2=paired.for_player2, attacks_first=first_attacker,
            )
        start_outcome = await live_start.start_live_match(bot, ctx, live_start.LiveStart(
            match=match_doc, host=host.host, clan=host.clan, player1=host.player1, player2=host.player2,
            player1_elo=host.player1_elo, player2_elo=host.player2_elo,
            reply=live_start.AutomaticLiveStartReply(), reservations=reservations,
            stored_reservation_id=host.stored_reservation_id,
        ))
        match start_outcome:
            case live_start.LiveStartSucceeded(message=started_message):
                request = HelperSequentialJobCreateRequest(
                    job_type=job_type, requested_by=str(ctx.author.id), payload=payload,
                )
                await launch_run(bot, ctx, LaunchRequest(
                    match=match_doc, side=LIVE_SIDE, player_tags=[host.player1.tag, host.player2.tag], request=request,
                    districts=list(FINAL_DISTRICTS), start_message_id=int(started_message.id),
                ))
            case live_start.LiveStartBusy():
                await ctx.send(f"{ERROR_EMOJI} The match changed before hosting could start.", ephemeral=True)
            case live_start.LiveStartRefused():
                return
            case live_start.LiveStartClanUnavailable():
                await ctx.send(f"{ERROR_EMOJI} **{host.clan.name}** is currently occupied.\n\n"
                               f"{await resources.available_resource_clans_text()}", ephemeral=True)
            case unreachable:
                assert_never(unreachable)
    finally:
        reservations.release()


async def launch_run(bot: ipy.Client, ctx: ipy.BaseContext, launch: LaunchRequest) -> None:
    match = launch.match
    actor_id = str(ctx.author.id)
    run = HelperSequentialRun(
        id=PydanticObjectId(),
        match_id=match.id, match_token=str(match.token), thread_id=str(match.thread), final_id=match.final_id,
        final_node_id=match.final_node_id, final_contestant_revision=match.final_contestant_revision,
        final_attempt=match.final_attempt, side=launch.side, host_clan_tag=launch.request.payload.host_clan_tag,
        player_tags=launch.player_tags, districts=launch.districts,
        create_request=launch.request.model_dump(by_alias=True, exclude_none=True),
        requested_by=actor_id, previous_run_id=launch.previous_run_id, start_message_id=launch.start_message_id,
        replay_baseline=launch.replay_baseline,
        state="CREATING", created_at=time.time(),
        events=[SequentialRunEvent(at=time.time(), kind="created", detail=", ".join(launch.districts),
                                   actor_id=actor_id)],
    )
    async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
        await _register_and_queue(bot, ctx, launch, run)


async def _register_and_queue(bot: ipy.Client, ctx: ipy.BaseContext, launch: LaunchRequest,
                              run: HelperSequentialRun) -> None:
    try:
        if launch.replay_source is None:
            if launch.request.job_type == "host_sequential_live_match_on_stored" or (
                    isinstance(launch.request.payload, HelperSequentialWarPayload)
                    and launch.request.payload.base_source == "stored"):
                run.layout_storage_ids = [launch.match.participants[side].base_store.reservation_id
                                          for side in result_sides(run.side)]
            await open_regular_run(run)
        else:
            await open_replay(run, launch.replay_source)
            run = await HelperSequentialRun.get(run.id)
    except FinalError as error:
        await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
        return
    except DuplicateKeyError:
        # The open run owns this match start, so it must not be rolled back here.
        await ctx.send(f"{ERROR_EMOJI} Another Helper run is already open for this side. "
                       "Use `/match helper status`.", ephemeral=True)
        return
    async with helper_session() as session:
        outcome = await helper_client().create(session, _saved_create_request(run))
    await apply_create_outcome(bot, ctx, run, outcome)


async def apply_create_outcome(
        bot: ipy.Client, ctx: ipy.BaseContext, run: HelperSequentialRun, outcome: HelperJobCreateOutcome,
) -> None:
    actor_id = str(ctx.author.id)
    match outcome:
        case HelperJobCreated(id=job_id):
            if not await transition(run, {"state": "ACTIVE", "job_id": job_id, "job_status": "queued"},
                                    "job_created", job_id, actor_id):
                current = await HelperSequentialRun.get(run.id)
                if current is None or not current.open:
                    try:
                        async with helper_session() as session:
                            await helper_client().cancel(session, job_id)
                    except (aiohttp.ClientError, TimeoutError):
                        logging.exception("Unable to cancel Helper job %s after its run closed", job_id)
                await ctx.send(f"{ERROR_EMOJI} The Helper run changed. Check `/match helper status`.", ephemeral=True)
                return
            start_watcher(bot, run.id)
            active = await HelperSequentialRun.get(run.id)
            try:
                if await progress_message(bot, active) is None:
                    await publish_progress(bot, active, ctx.channel)
                else:
                    await refresh_progress(bot, active)
            except ipy.errors.HTTPException:
                logging.exception("Unable to post Helper sequential progress for run %s", run.id)
                await record_event(run, "progress_unpublished")
                await ctx.send(f"{IMPORTANT_EMOJI} Helper sequential hosting started and is being tracked, but the "
                               "progress message could not be posted. Run `/match helper recover` to post it.",
                               ephemeral=True)
                return
            await ctx.send(f"{SUCCESS_EMOJI} Helper sequential hosting started. Progress is posted in this thread.",
                           ephemeral=True)
        case HelperJobCreateConflict(error=error) | HelperJobCreateRejected(error=error):
            reason = f"Helper rejected the job: {error or 'no reason given'}"
            await close_run(run, reason, actor_id)
            notice = await rollback_first_run(ctx, run)
            if run.replay_baseline is not None:
                closed = await HelperSequentialRun.get(run.id)
                if await progress_message(bot, closed) is None:
                    await publish_progress(bot, closed, ctx.channel)
                else:
                    await refresh_progress(bot, closed)
            await ctx.send(f"{ERROR_EMOJI} {reason}{notice}", ephemeral=True)
        case HelperJobCreateUnavailable() | HelperJobCreateAcceptedInvalid():
            await transition(run, {"state": "UNCERTAIN"}, "create_uncertain", actor_id=actor_id)
            await publish_progress(bot, await HelperSequentialRun.get(run.id), ctx.channel)
            next_step = "review your replay options" if run.replay_baseline is not None else "check and adopt it"
            await ctx.send(f"{IMPORTANT_EMOJI} Helper's response could not be confirmed, so the job may be running. "
                           f"Run `/match helper recover` to {next_step}.", ephemeral=True)
        case unreachable:
            assert_never(unreachable)


async def rollback_first_run(
        ctx: ipy.BaseContext, run: HelperSequentialRun, *, retryable: bool = False,
) -> str:
    if run.previous_run_id is not None:
        return ""
    match = await Match.get(run.match_id)
    if match is None:
        return "\n\nThe match no longer exists."
    side = _start_side(run)
    latest = await latest_run(run.match_id, run.side)
    if (latest is None or latest.id != run.id or not run.start_message_id or str(match.thread) != run.thread_id
            or match.host_clans[side] not in (None, run.host_clan_tag)
            or match.old_msgs[side] != run.start_message_id
            or retryable and await stale_reason(run, match) is not None):
        return "\n\nThe start changed; no rollback was applied."
    missing_message_id = None
    if retryable:
        try:
            message = await ctx.bot.cache.fetch_message(ctx.channel.id, run.start_message_id, force=True)
        except ipy.errors.NotFound:
            message = None
            missing_message_id = run.start_message_id
        else:
            if message is None:
                raise TerminalCleanupPending("Unable to confirm the original match-start message.")
    else:
        message = await ctx.channel.fetch_message(run.start_message_id)
    try:
        if run.side == LIVE_SIDE:
            aborted = await live_start.abort_live_start(ctx, live_start.LiveAbort(match=match, message=message))
        else:
            aborted = (message is not None or missing_message_id is not None) and await war_start.abort_war_start(
                ctx, war_start.WarAbort(match=match, player=run.side, message=message,
                                       confirmed_missing_message_id=missing_message_id),
            )
    except BaseStoreMessageConflict as error:
        if retryable:
            raise TerminalCleanupPending(str(error)) from error
        return f"\n\nMatch aborted. {error}"
    if not aborted and retryable:
        raise TerminalCleanupPending("The match start could not be rolled back safely.")
    if aborted and run.host_clan_tag not in match.host_clans:
        # A previous attempt may have cleared the match binding before failing to release the clan.
        await resources.free_clan(run.host_clan_tag, expected_thread=run.thread_id)
    await record_event(run, "start_rolled_back" if aborted else "rollback_failed", actor_id=str(ctx.author.id))
    return ("\n\nMatch aborted." if aborted
            else "\n\nMatch could not be aborted safely, please contact a helper.")


def sides_stored(match: Match, side: int) -> bool:
    return all(all(match.participants[player].result) for player in result_sides(side))


def _start_side(run: HelperSequentialRun) -> int:
    return 0 if run.side == LIVE_SIDE else run.side


def progress_components(run: HelperSequentialRun, match: Match | None) -> list[ipy.ActionRow]:
    replay_active = match is not None and isinstance(match.final_replay_run_id, PydanticObjectId)
    eligible = (not run.open and not run.terminal_cleanup
                and (run.job_id is not None or run.replay_baseline is not None) and match is not None
                and match.host_clans[_start_side(run)] == run.host_clan_tag and not replay_active)
    can_continue = eligible and not is_match_finished(match) and not sides_stored(match, run.side)
    can_replay = eligible and not isinstance(match.final_result_id, str) and match.final_superseded is not True
    buttons = ui.progress_components(
        run, can_continue=can_continue, can_submit=match is not None and not replay_active and not run.terminal_cleanup
        and complete_stored_results(match), match_token=run.match_token, can_replay=can_replay,
    )
    return [ipy.ActionRow(*buttons)] if buttons else []


def progress_view_key(run: HelperSequentialRun, match: Match | None, components: list[ipy.ActionRow]) -> str:
    # The status line's check time changes on every poll; on its own it is no reason to edit the message.
    embed = ui.progress_embed(run.model_copy(update={"last_polled_at": None}), match)
    return repr((embed.to_dict(), [row.to_dict() for row in components]))


async def publish_progress(bot: ipy.Client, run: HelperSequentialRun, channel: ipy.TYPE_MESSAGEABLE_CHANNEL) -> None:
    match = await Match.get(run.match_id)
    components = progress_components(run, match)
    message = await channel.send(embed=ui.progress_embed(run, match), components=components)
    _PROGRESS_SHOWN[run.id] = progress_view_key(run, match, components)
    await HelperSequentialRun.get_pymongo_collection().update_one(
        {"_id": run.id}, {"$set": {"progress_channel_id": int(channel.id), "progress_message_id": int(message.id)}},
    )


async def progress_message(bot: ipy.Client, run: HelperSequentialRun) -> ipy.Message | None:
    if run.progress_channel_id is None or run.progress_message_id is None:
        return None
    try:
        channel = await bot.fetch_channel(run.progress_channel_id)
        return await channel.fetch_message(run.progress_message_id) if channel else None
    except ipy.errors.NotFound:
        return None


async def refresh_progress(bot: ipy.Client, run: HelperSequentialRun, *, retire: bool = False) -> None:
    if run.progress_channel_id is None or run.progress_message_id is None:
        return
    match = await Match.get(run.match_id)
    components = [] if retire else progress_components(run, match)
    shown = progress_view_key(run, match, components)
    if _PROGRESS_SHOWN.get(run.id) == shown:
        return
    message = await progress_message(bot, run)
    if message is None:
        return
    try:
        await edit_channel_message(message, embed=ui.progress_embed(run, match), components=components)
    except ipy.errors.HTTPException:
        logging.exception("Unable to publish Helper sequential progress for run %s", run.id)
        return
    _PROGRESS_SHOWN[run.id] = shown


async def stale_reason(run: HelperSequentialRun, match: Match | None) -> str | None:
    if match is None:
        return "The match no longer exists."
    final = await EloFinal.find_one({"_id": PydanticObjectId(run.final_id)}, projection_model=_FinalStateProjection)
    if final is not None and final.state in {"CANCELLING", "CANCELLED"}:
        return "The Final was cancelled."
    if match.final_superseded or (match.final_contestant_revision, match.final_attempt) != (
            run.final_contestant_revision, run.final_attempt):
        return "The Final pairing changed."
    if match.final_result_id is not None:
        return "The Final result was submitted."
    return None


def completed_codes(result: HelperSequentialResult | None) -> set[str]:
    return played_district_codes(result) if result else set()


async def sync_run(bot: ipy.Client, run_id: PydanticObjectId) -> HelperSequentialRun | None:
    run = await _sync_run(bot, run_id)
    if run is not None and run.side == LIVE_SIDE:
        # Outside the run lock: the scoreboard takes the match message lock.
        await refresh_live_scoreboard(bot, run.match_id)
    return run


async def _sync_run(bot: ipy.Client, run_id: PydanticObjectId) -> HelperSequentialRun | None:
    async with _RUN_LOCKS.setdefault(run_id, anyio.Lock()):
        run = await HelperSequentialRun.get(run_id)
        if run is None:
            return None
        if run.terminal_cleanup:
            await reconcile_terminal_run(bot, run)
            run = await HelperSequentialRun.get(run_id)
        elif run.open and run.state == "ACTIVE":
            run = await _poll_active_run(bot, run)
        else:
            return run
        if run is not None:
            await refresh_progress(bot, run)
        return run


async def _poll_active_run(
        bot: ipy.Client, run: HelperSequentialRun, *, cancel_ctx: ipy.ComponentContext | None = None,
) -> HelperSequentialRun | None:
    match = await Match.get(run.match_id)
    stale = await stale_reason(run, match)
    client = helper_client()
    async with helper_session() as session:
        outcome = await client.read(session, run.job_id)
        if (stale or run.cancel_requested_by) and isinstance(outcome, HelperSequentialJob) and (
            outcome.status not in TERMINAL_JOB_STATUSES
        ):
            try:
                await client.cancel(session, run.job_id)
            except (aiohttp.ClientError, TimeoutError) as error:
                await record_event(run, "cancel_failed", str(error))
            else:
                outcome = await client.read(session, run.job_id)
    await apply_read(bot, run, match, outcome, stale, cancel_ctx=cancel_ctx)
    return await HelperSequentialRun.get(run.id)


async def apply_read(
        bot: ipy.Client,
        run: HelperSequentialRun,
        match: Match | None,
        outcome: HelperSequentialJob | HelperJobNotFound | HelperTrackingFailure,
        stale: str | None,
        *,
        cancel_ctx: ipy.ComponentContext | None = None,
) -> None:
    collection = HelperSequentialRun.get_pymongo_collection()
    now = time.time()
    match outcome:
        case HelperJobNotFound():
            await close_run(run, "Helper no longer has this job. A manager must check the match.",
                            updates={"last_polled_at": now})
        case HelperTrackingFailure(reason=reason):
            update = {"$set": {"last_polled_at": now, "last_poll_error": reason}, "$inc": {"poll_failures": 1}}
            if run.poll_failures == 0:
                update |= event_push("poll_failed", reason)
            await collection.update_one({"_id": run.id}, update)
        case HelperSequentialJob() as job:
            if run.replay_baseline is not None and (job.id != run.job_id or not job_fits_run(run, job)):
                reason = "Helper returned a job for a different replay or player pairing."
                await collection.update_one({"_id": run.id}, {
                    "$set": {"last_polled_at": now, "last_poll_error": reason}, "$inc": {"poll_failures": 1},
                })
                return
            snapshot = job.result.model_dump(mode="json") if job.result else run.snapshot
            await collection.update_one({"_id": run.id}, {"$set": {
                "snapshot": snapshot, "job_status": job.status, "error": job.error, "last_polled_at": now,
                "poll_failures": 0, "last_poll_error": None,
            }})
            if job.status != run.job_status:
                await record_event(run, "status", job.status)
            for code in sorted(completed_codes(job.result or run_result(run)) - completed_codes(run_result(run))):
                await record_event(run, "district_played", code)
            if match is not None and stale is None:
                if run.replay_baseline is not None:
                    if result := job.result or run_result(run):
                        await store_replay_scores(run, result)
                elif job.result is not None:
                    for stored in await store_verified_scores(run, job.result, match):
                        await record_event(run, "score_stored", stored)
            if job.status in TERMINAL_JOB_STATUSES:
                detail = f": {job.error}" if job.error else ""
                result = job.result or run_result(run)
                any_posted = result is not None and any(
                    challenge.posted_at is not None
                    for challenges in result.challenges.values() for challenge in challenges.values()
                )
                cleanup = None
                if stale is None:
                    rollback = (job.status == "cancelled" and run.cancel_requested_by and not any_posted
                                and run.previous_run_id is None)
                    cleanup = "rollback" if rollback else "finish"
                cleanup_until = time.time() + TERMINAL_CLEANUP_RETRY_SECONDS if cleanup else None
                if await close_run(
                    run, stale or f"Helper job {job.status}{detail}.",
                    updates={"terminal_cleanup": cleanup, "terminal_cleanup_until": cleanup_until},
                ) and cleanup:
                    await reconcile_terminal_run(
                        bot, run.model_copy(update={"terminal_cleanup": cleanup,
                                                    "terminal_cleanup_until": cleanup_until}),
                        cancel_ctx=cancel_ctx,
                    )
        case unreachable:
            assert_never(unreachable)


async def reconcile_terminal_run(
        bot: ipy.Client, run: HelperSequentialRun, *, cancel_ctx: ipy.ComponentContext | None = None,
) -> None:
    mode = run.terminal_cleanup
    if mode not in ("finish", "rollback"):
        return
    try:
        if mode == "finish":
            await finish_stored_sides(bot, run)
        else:
            try:
                channel = (cancel_ctx.channel if cancel_ctx is not None
                           else await bot.cache.fetch_channel(int(run.thread_id), force=True))
            except ipy.errors.NotFound:
                # The confirmed deleted-thread path owns all remaining effects.
                pass
            else:
                if channel is None:
                    raise TerminalCleanupPending("Unable to confirm the original match thread.")
                ctx = cancel_ctx or SimpleNamespace(
                    bot=bot, channel=channel, author=SimpleNamespace(id=run.cancel_requested_by),
                )
                await rollback_first_run(ctx, run, retryable=True)
    except (TerminalCleanupPending, ipy.errors.HTTPException) as error:
        if run.terminal_cleanup_until is None or time.time() < run.terminal_cleanup_until:
            raise
        # Retrying forever would keep the clan, new runs and Final result entry blocked; report it instead.
        logging.error("Helper run %s gave up its %s cleanup: %s", run.id, mode, error)
        await HelperSequentialRun.get_pymongo_collection().update_one(
            {"_id": run.id, "open": False, "terminal_cleanup": mode},
            {"$set": {"terminal_cleanup": None, "close_reason": CLEANUP_ABANDONED_REASON},
             **event_push("cleanup_abandoned", str(error))},
        )
        return
    await HelperSequentialRun.get_pymongo_collection().update_one(
        {"_id": run.id, "open": False, "terminal_cleanup": mode}, {"$set": {"terminal_cleanup": None}},
    )


async def finish_stored_sides(bot: ipy.Client, run: HelperSequentialRun) -> None:
    match = await Match.get(run.match_id)
    side = _start_side(run)
    if (match is None or str(match.thread) != run.thread_id or match.final_superseded
            or (match.final_id, match.final_node_id, match.final_contestant_revision, match.final_attempt)
            != (run.final_id, run.final_node_id, run.final_contestant_revision, run.final_attempt)
            or match.host_clans[side] != run.host_clan_tag or match.old_msgs[side] != run.start_message_id):
        return
    match_commands = None
    preserve_live_clan = run.replay_baseline is not None and run.side == LIVE_SIDE and not sides_stored(match, LIVE_SIDE)
    for side in result_sides(run.side):
        if run.replay_baseline is not None:
            index = result_sides(run.side).index(side)
            if all(scores[index] for scores in run.replay_baseline.values()):
                continue
        if all(match.participants[side].result):
            if match_commands is None:
                match_commands = bot.get_ext("MatchCommands")
                if match_commands is None:
                    raise TerminalCleanupPending("The match extension is not ready for Helper cleanup.")
            await match_commands._finish_stored_result_side(
                match, side, **({"release_clan": False} if preserve_live_clan else {}),
            )


def is_watching(run_id: PydanticObjectId) -> bool:
    task = _WATCHERS.get(run_id)
    return task is not None and not task.done()


async def restart_watchers(bot: ipy.Client) -> None:
    candidates = await HelperSequentialRun.find({"$or": [
        {"open": True, "state": "ACTIVE", "job_id": {"$type": "string"}},
        {"open": False, "terminal_cleanup": {"$in": ["finish", "rollback"]}},
    ]}).to_list()
    for run in candidates:
        start_watcher(bot, run.id)


def start_watcher(bot: ipy.Client, run_id: PydanticObjectId) -> None:
    if is_watching(run_id):
        return
    task = asyncio.create_task(watch_run(bot, run_id), name=f"helper_sequential_run:{run_id}")
    _WATCHERS[run_id] = task
    task.add_done_callback(lambda done: _watcher_finished(run_id, done))


def _watcher_finished(run_id: PydanticObjectId, task: asyncio.Task[None]) -> None:
    if _WATCHERS.get(run_id) is task:
        del _WATCHERS[run_id]
    if not task.cancelled() and task.exception() is not None:
        logging.error("Helper sequential watcher %s stopped", task.get_name(), exc_info=task.exception())


async def watch_run(bot: ipy.Client, run_id: PydanticObjectId) -> None:
    delay = POLL_INTERVAL_SECONDS
    while True:
        try:
            run = await sync_run(bot, run_id)
        except ipy.errors.HTTPException as error:
            if error.status not in {408, 429} and not 500 <= error.status < 600:
                raise
            logging.exception("Unable to sync Helper sequential run %s; retrying in %ss", run_id, delay)
        except (PyMongoError, TerminalCleanupPending):
            logging.exception("Unable to sync Helper sequential run %s; retrying in %ss", run_id, delay)
        else:
            if run is None or (not run.terminal_cleanup and (not run.open or run.state != "ACTIVE")):
                return
            delay = POLL_INTERVAL_SECONDS
            await anyio.sleep(min(POLL_INTERVAL_SECONDS * 2 ** run.poll_failures, MAX_POLL_BACKOFF_SECONDS))
            continue
        await anyio.sleep(delay)
        delay = min(delay * 2, MAX_POLL_BACKOFF_SECONDS)


async def choose(
        bot: ipy.Client, ctx: ipy.BaseContext, prompt: str, *buttons: ipy.Button,
) -> ipy.ComponentContext | None:
    """Ask privately; return the click with the prompt's buttons removed, or None once the prompt expires.

    The caller can write the outcome over the question with `used.edit("@original", ...)`.
    """
    row = ipy.ActionRow(*buttons)
    message = await ctx.send(prompt, components=row, ephemeral=True)
    try:
        used = (await bot.wait_for_component(components=row, messages=int(message.id),
                                             timeout=PROMPT_TIMEOUT_SECONDS)).ctx
    except TimeoutError:
        await ctx.edit(message, content=f"{ERROR_EMOJI} Confirmation expired. Nothing changed.", components=[])
        return None
    await used.edit_origin(components=[])
    return used


async def cancel_run(bot: ipy.Client, ctx: ipy.ComponentContext, run_id: PydanticObjectId) -> None:
    run = await HelperSequentialRun.get(run_id)
    if run is None or not run.open:
        await ctx.send(f"{ERROR_EMOJI} This Helper run has already ended.", ephemeral=True)
        return
    if str(ctx.author.id) != run.requested_by and not is_staff(ctx.author):
        await ctx.send(f"{ERROR_EMOJI} Only the requester or staff can cancel this Helper run.", ephemeral=True)
        return
    if run.state != "ACTIVE":
        await ctx.send(f"{ERROR_EMOJI} Helper has not confirmed this job yet. Run `/match helper recover` first.",
                       ephemeral=True)
        return
    used = await choose(
        bot, ctx,
        (f"{IMPORTANT_EMOJI} Cancel this replay? Verified score replacements are kept."
         if run.replay_baseline is not None else
         f"{IMPORTANT_EMOJI} Cancel this Helper run? If Helper has not posted a challenge yet, the match start is "
         "rolled back. Otherwise the match and its stored scores are kept, and you can continue the remaining "
         "districts later."),
        ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=ui.CROSS_EMOJI,
                   custom_id="seq_cancel_confirm"),
        ipy.Button(style=ipy.ButtonStyle.GRAY, label="Back", custom_id="seq_cancel_back"),
    )
    if used is None or used.custom_id != "seq_cancel_confirm":
        return

    async def report(outcome: str) -> None:
        await used.edit("@original", content=outcome)

    async with _RUN_LOCKS.setdefault(run_id, anyio.Lock()):
        run = await HelperSequentialRun.get(run_id)
        if run is None or not run.open:
            await report(f"{ERROR_EMOJI} This Helper run has already ended.")
            return
        if not await transition(run, {"cancel_requested_by": str(ctx.author.id)}, "cancel_requested",
                                actor_id=str(ctx.author.id)):
            await report(f"{ERROR_EMOJI} The Helper run changed. Use `/match helper status`.")
            return
        run = run.model_copy(update={"cancel_requested_by": str(ctx.author.id)})
        start_watcher(bot, run.id)
        try:
            run = await _poll_active_run(bot, run, cancel_ctx=ctx)
        except (PyMongoError, ipy.errors.HTTPException, TerminalCleanupPending):
            logging.exception("Helper cancellation for run %s remains pending", run_id)
            await report(f"{IMPORTANT_EMOJI} The cancellation request was saved. Local cleanup will retry. "
                         "Use `/match helper status` to check it.")
            return
        if run is None or run.open:
            if run is not None:
                await refresh_progress(bot, run)
            await report(f"{IMPORTANT_EMOJI} The cancellation request is saved, but Helper has not stopped. "
                         "Check it with `/match helper status`.")
            return
        await refresh_progress(bot, run)
    if run.terminal_cleanup:
        await report(f"{IMPORTANT_EMOJI} Helper stopped, but local cleanup is still pending. "
                     "Use `/match helper recover` to check it.")
    elif run.job_status == "cancelled":
        await report(f"{SUCCESS_EMOJI} The Helper run was cancelled.")
    else:
        await report(f"{IMPORTANT_EMOJI} The Helper run ended before cancellation was confirmed.")


def _saved_create_request(run: HelperSequentialRun) -> HelperSequentialJobCreateRequest:
    payload = dict(run.create_request["payload"])
    job_type = run.create_request["type"]
    if job_type == "host_sequential_live_match" and payload.pop("base_source", None) == "stored":
        job_type = "host_sequential_live_match_on_stored"
    return HelperSequentialJobCreateRequest.model_validate({**run.create_request, "type": job_type, "payload": payload})


def continuation_request(run: HelperSequentialRun, remaining: list[str], actor_id: str) -> HelperSequentialJobCreateRequest:
    request = _saved_create_request(run)
    payload = request.payload.model_dump(exclude_none=True)
    payload["send_instructions_in_chat"] = False
    indexes = [run.districts.index(district) for district in remaining]
    if "districts" in payload:
        payload["districts"] = remaining
    for key in ("base_links", "base_links_for_player_1", "base_links_for_player_2"):
        if key in payload:
            payload[key] = [payload[key][index] for index in indexes]
    return HelperSequentialJobCreateRequest.model_validate(
        {"type": request.job_type, "requested_by": actor_id, "payload": payload},
    )


async def _continuation_options(
        ctx: ipy.BaseContext, run: HelperSequentialRun,
) -> tuple[Match, HelperSequentialRun, list[str]] | None:
    latest = await latest_run(run.match_id, run.side)
    if latest is None or run.id != latest.id:
        await ctx.send(f"{ERROR_EMOJI} A newer Helper run exists for this match. "
                       "Use `/match helper recover`.", ephemeral=True)
        return None
    if latest.terminal_cleanup:
        await ctx.send(f"{IMPORTANT_EMOJI} Helper cleanup is pending. Use `/match helper recover`.", ephemeral=True)
        return None
    match = await Match.get(run.match_id)
    if stale := await stale_reason(run, match):
        await ctx.send(f"{ERROR_EMOJI} {stale}", ephemeral=True)
        return None
    if is_match_finished(match):
        await ctx.send(f"{ERROR_EMOJI} This match has already finished.", ephemeral=True)
        return None
    if isinstance(match.final_replay_run_id, PydanticObjectId):
        await ctx.send(f"{ERROR_EMOJI} Wait for the district replay to finish.", ephemeral=True)
        return None
    current_clan = match.host_clans[_start_side(run)]
    if not current_clan:
        subject, command = (("This match", "`/match autostart`") if run.side == LIVE_SIDE
                            else ("This side", "`/match autostart` with `player`"))
        paused = any(side in match.final_scouting_paused_sides for side in result_sides(run.side))
        reason = "was aborted" if paused else "has no active host"
        await ctx.send(f"{ERROR_EMOJI} {subject} {reason}. Start it again with {command}.",
                       ephemeral=True)
        return None
    if current_clan != run.host_clan_tag:
        names = await resources.resource_clan_names({run.host_clan_tag, current_clan})
        await ctx.send(f"{ERROR_EMOJI} This Helper run was hosted in **{names[run.host_clan_tag]}**. "
                       f"The current host clan is **{names[current_clan]}**.", ephemeral=True)
        return None
    history = [earlier for earlier in await match_runs(match.id, run.side)
               if (earlier.final_contestant_revision, earlier.final_attempt)
               == (run.final_contestant_revision, run.final_attempt)]
    remaining = remaining_districts(match, history)
    if not remaining:
        await ctx.send(f"{SUCCESS_EMOJI} Every district was played. Enter any missing scores with **Submit Result**.",
                       ephemeral=True)
        return None
    original = original_run(run, history)
    if not set(remaining).issubset(original.districts):
        await ctx.send(f"{ERROR_EMOJI} The saved Helper layouts are missing for some districts.", ephemeral=True)
        return None
    return match, original, remaining


async def continue_run(
        bot: ipy.Client, ctx: ipy.BaseContext, run: HelperSequentialRun, start: str | None = None,
) -> None:
    async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
        options = await _continuation_options(ctx, run)
        if options is None:
            return
        match, original, remaining = options
        if start is not None:
            if start not in remaining:
                await ctx.send(f"{ERROR_EMOJI} That district is no longer pending. Open **Continue** again.",
                               ephemeral=True)
                return
            remaining = remaining[remaining.index(start):]
        actor_id = str(ctx.author.id)
        await launch_run(bot, ctx, LaunchRequest(
            match=match, side=run.side, player_tags=run.player_tags,
            request=continuation_request(original, remaining, actor_id), districts=remaining,
            start_message_id=run.start_message_id, previous_run_id=run.id,
        ))


async def _pick_start_district(bot: ipy.Client, ctx: ipy.ComponentContext, districts: list[str]) -> str | None:
    selected = await _pick_districts(bot, ctx, [districts[0]], lambda chosen: ui.continuation_picker(districts, chosen[0]))
    return selected[0] if selected else None


async def _pick_districts(
        bot: ipy.Client, ctx: ipy.ComponentContext, selected: list[str],
        picker: Callable[[list[str]], tuple[str, list[ipy.ActionRow]]],
) -> list[str] | None:
    text, rows = picker(selected)
    message = await ctx.send(text, components=rows, ephemeral=True)

    send_selection, selections = anyio.create_memory_object_stream[tuple[ipy.ComponentContext, anyio.Event]](float("inf"))

    async def acknowledge_selection(used: ipy.ComponentContext, acknowledged: anyio.Event) -> None:
        await used.defer(edit_origin=True)
        acknowledged.set()

    async def update_selection() -> None:
        async with selections:
            async for used, acknowledged in selections:
                await acknowledged.wait()
                content, components = picker(used.values)
                await used.edit_origin(content=content, components=components)

    async with anyio.create_task_group() as tasks:
        def is_confirmation(event: ipy.events.Component) -> bool:
            nonlocal selected
            used = event.ctx
            if used.author.id != ctx.author.id:
                return False
            if used.custom_id == ui.CONTINUE_CONFIRM:
                return bool(selected)
            selected = used.values
            acknowledged = anyio.Event()
            tasks.start_soon(acknowledge_selection, used, acknowledged)
            send_selection.send_nowait((used, acknowledged))
            return False

        tasks.start_soon(update_selection)
        try:
            confirmed = (await bot.wait_for_component(
                messages=int(message.id), components=rows, check=is_confirmation, timeout=PROMPT_TIMEOUT_SECONDS,
            )).ctx
        except TimeoutError:
            confirmed = None
        else:
            await confirmed.defer(edit_origin=True)
        finally:
            send_selection.close()
    if confirmed is None:
        await ctx.edit(message, components=[])
        return None
    await confirmed.edit_origin(components=[])
    return selected


async def continue_from_button(bot: ipy.Client, ctx: ipy.ComponentContext, run_id: PydanticObjectId) -> None:
    await ctx.defer(ephemeral=True)
    run = await HelperSequentialRun.get(run_id)
    if run is None or run.open:
        await ctx.send(f"{ERROR_EMOJI} This Helper run cannot be continued.", ephemeral=True)
        return
    if str(ctx.author.id) != run.requested_by and not is_staff(ctx.author):
        await ctx.send(f"{ERROR_EMOJI} Only the requester or staff can continue this Helper run.", ephemeral=True)
        return
    async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
        options = await _continuation_options(ctx, run)
    if options is not None and (start := await _pick_start_district(bot, ctx, options[2])) is not None:
        await continue_run(bot, ctx, run, start)


async def replay_from_button(bot: ipy.Client, ctx: ipy.ComponentContext, run_id: PydanticObjectId) -> None:
    await ctx.defer(ephemeral=True)
    if not is_staff(ctx.author):
        await ctx.send(f"{ERROR_EMOJI} Only helpers can replay districts.", ephemeral=True)
        return
    run = await HelperSequentialRun.get(run_id)
    if (run is None or run.open or run.terminal_cleanup or ctx.channel_id != int(run.thread_id)
            or ctx.message_id != run.progress_message_id):
        await ctx.send(f"{ERROR_EMOJI} Use **Replay** on the current Helper progress message.", ephemeral=True)
        return
    match = await Match.get(run.match_id)
    stale = await stale_reason(run, match)
    latest = await latest_run(run.match_id, run.side)
    if stale or latest is None or latest.id != run.id:
        await ctx.send(f"{ERROR_EMOJI} {stale or 'A newer Helper run exists. Use its progress message.'}", ephemeral=True)
        return
    if match.final_replay_run_id or match.host_clans[_start_side(run)] != run.host_clan_tag:
        await ctx.send(f"{ERROR_EMOJI} Replay is unavailable while hosting is active or the host clan has changed.",
                       ephemeral=True)
        return
    history = await match_runs(match.id, run.side)
    original = original_run(run, history)
    baseline = replay_scores(match, run.side)
    scores = {district: baseline[district] for district in FINAL_DISTRICTS if district in original.districts}
    if not scores:
        await ctx.send(f"{ERROR_EMOJI} The original layouts are unavailable for Replay.", ephemeral=True)
        return
    selected = await _pick_districts(bot, ctx, [], lambda chosen: ui.replay_picker(scores, chosen))
    if not selected:
        return
    districts = [district for district in scores if district in selected]
    if len(districts) != len(selected):
        await ctx.send(f"{ERROR_EMOJI} The selected districts are unavailable. Open **Replay** again.", ephemeral=True)
        return

    async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
        reservations = []
        try:
            for side in (0, 1):
                reservation = await resources.try_reserve_resource_match_side(str(match.token), side)
                if reservation is None:
                    await ctx.send(f"{ERROR_EMOJI} Another hosting action is in progress.", ephemeral=True)
                    return
                reservations.append(reservation)
            await launch_run(bot, ctx, LaunchRequest(
                match=match, side=run.side, player_tags=run.player_tags, districts=districts,
                request=continuation_request(original, districts, str(ctx.author.id)),
                start_message_id=run.start_message_id, previous_run_id=run.id,
                replay_source=original, replay_baseline=baseline,
            ))
            latest = await latest_run(run.match_id, run.side)
            if latest is not None and latest.id != run.id:
                await refresh_progress(bot, run, retire=True)
        finally:
            for reservation in reversed(reservations):
                reservation.release()


def job_fits_run(run: HelperSequentialRun, job: HelperSequentialJob) -> bool:
    # Helper does not echo the create payload, so the challenged districts and player count identify the job.
    if job.result is None:
        return True
    challenges = job.result.challenges
    return len(challenges) == len(result_sides(run.side)) and all(
        {HELPER_DISTRICT_NAMES.get(code) for code in districts} == set(run.districts) for districts in challenges.values()
    )


async def adopt_uncertain(bot: ipy.Client, ctx: ipy.SlashContext, run: HelperSequentialRun) -> None:
    replay = run.replay_baseline is not None
    prompt = (f"{IMPORTANT_EMOJI} Helper did not confirm this replay. A retry can start these districts again."
              if replay else f"{IMPORTANT_EMOJI} Helper never confirmed this job. **Check and adopt** asks Helper "
              "again; if Helper already has the job it is adopted, otherwise Helper starts it now. "
              "**Discard** closes this record only.")
    used = await choose(
        bot, ctx, prompt,
        ipy.Button(style=ipy.ButtonStyle.GRAY, label="Try Again" if replay else "Check and adopt",
                   custom_id="seq_adopt"),
        (ipy.Button(style=ipy.ButtonStyle.GRAY, label="Back", custom_id="seq_adopt_back") if replay else
         ipy.Button(style=ipy.ButtonStyle.DANGER, label="Discard", custom_id="seq_discard")),
    )
    choice = used.custom_id if used is not None else None
    if choice is None or choice == "seq_adopt_back":
        return
    async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
        current = await HelperSequentialRun.get(run.id)
        if current is None or not current.open or current.state not in ("CREATING", "UNCERTAIN"):
            await ctx.send(f"{ERROR_EMOJI} The Helper run changed. Check `/match helper status`.", ephemeral=True)
            return
        if current.replay_baseline is not None:
            try:
                await validate_replay_retry(current)
            except FinalError as error:
                await close_run(current, str(error), str(ctx.author.id))
                await refresh_progress(bot, await HelperSequentialRun.get(run.id))
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        await _apply_recovery_choice(bot, ctx, current, choice)


async def _apply_recovery_choice(bot: ipy.Client, ctx: ipy.SlashContext, run: HelperSequentialRun, choice: str) -> None:
    actor_id = str(ctx.author.id)
    if choice == "seq_discard":
        await close_run(run, "Discarded by staff. Helper may still be hosting; check in game.", actor_id)
        await refresh_progress(bot, await HelperSequentialRun.get(run.id))
        await ctx.send(f"{SUCCESS_EMOJI} The unconfirmed Helper run was discarded.", ephemeral=True)
        return
    request = _saved_create_request(run)
    async with helper_session() as session:
        outcome = await helper_client().create(session, request)
        if run.replay_baseline is not None and (
                isinstance(outcome, HelperJobCreateConflict) or isinstance(outcome, HelperJobCreateRejected)
                and (outcome.error or "").startswith((HELPER_SEQUENTIAL_RESERVATION_PREFIX, "clan_has_open_job:"))):
            await ctx.send(f"{IMPORTANT_EMOJI} Helper already has a hosting job. Wait for it to finish before retrying.",
                           ephemeral=True)
            return
        if (isinstance(outcome, HelperJobCreateRejected)
                and (outcome.error or "").startswith(HELPER_SEQUENTIAL_RESERVATION_PREFIX)):
            job_id = outcome.error.removeprefix(HELPER_SEQUENTIAL_RESERVATION_PREFIX)
            existing = await helper_client().read(session, job_id)
            # A job from before this run (an earlier attempt in the same clan) is never adopted.
            if (isinstance(existing, HelperSequentialJob) and existing.job_type == request.job_type
                    and existing.created_at >= run.created_at - HELPER_CLOCK_SKEW_SECONDS
                    and job_fits_run(run, existing)):
                outcome = HelperJobCreated(id=job_id)
    await record_event(run, "adopt_checked", type(outcome).__name__, actor_id)
    await apply_create_outcome(bot, ctx, run, outcome)


async def recover(bot: ipy.Client, ctx: ipy.SlashContext, match: Match, side: int) -> None:
    run = await latest_run(match.id, side)
    if run is None:
        await ctx.send(f"{ERROR_EMOJI} There is no Helper run to recover here. Use autostart to start one.",
                       ephemeral=True)
        return
    actor_id = str(ctx.author.id)
    await record_event(run, "recover", actor_id=actor_id)
    if run.open and run.state in ("CREATING", "UNCERTAIN"):
        await adopt_uncertain(bot, ctx, run)
        return
    if run.open or run.terminal_cleanup:
        if not is_watching(run.id):
            try:
                run = await sync_run(bot, run.id)
            except (PyMongoError, ipy.errors.HTTPException, TerminalCleanupPending):
                start_watcher(bot, run.id)
                logging.exception("Recovered Helper run %s still needs reconciliation", run.id)
                await ctx.send(f"{IMPORTANT_EMOJI} Helper recovery is scheduled to retry.", ephemeral=True)
                return
            if run is None:
                await ctx.send(f"{ERROR_EMOJI} The Helper run no longer exists.", ephemeral=True)
                return
            if run.open or run.terminal_cleanup:
                start_watcher(bot, run.id)
        if await progress_message(bot, run) is None:
            await publish_progress(bot, run, ctx.channel)
        state = ("is finishing local cleanup" if run.terminal_cleanup else
                 "is being tracked" if run.open else f"has ended: {run.close_reason}")
        await ctx.send(f"{SUCCESS_EMOJI} The Helper run {state}", ephemeral=True)
        return
    if sides_stored(match, side):
        if not await stale_reason(run, match):
            if await progress_message(bot, run) is None:
                await publish_progress(bot, run, ctx.channel)
            else:
                await refresh_progress(bot, run)
        await ctx.send(f"{SUCCESS_EMOJI} All scores for this side are stored. Check the Helper progress message.",
                       ephemeral=True)
        return
    await continue_run(bot, ctx, run)


async def run_checks(
        bot: ipy.Client, run: HelperSequentialRun, match: Match, clan_names: dict[str, str],
) -> tuple[list[str], str | None]:
    stale = await stale_reason(run, match)
    checks = [ui.check_line(stale is None, stale or "The run matches the current Final pairing.")]
    tag = match.host_clans[_start_side(run)]
    name = clan_names[tag] if tag else "None assigned"
    checks.append(ui.check_line(tag == run.host_clan_tag, f"Match host clan: {name}"))
    message = await progress_message(bot, run)
    checks.append(ui.check_line(message is not None, "Progress message exists." if message
                                else "Progress message is missing; `/match helper recover` posts a new one."))
    if run.open and run.state == "ACTIVE":
        checks.append(ui.check_line(is_watching(run.id), "A watcher is running in this bot process."
                                    if is_watching(run.id) else "No watcher in this bot process."))
    return checks, message.jump_url if message else None


async def status(bot: ipy.Client, ctx: ipy.SlashContext, match: Match, side: int | None, *, export: bool,
                 hidden: bool) -> None:
    run = await latest_run(match.id, side)
    if run is None:
        await ctx.send(f"{ERROR_EMOJI} This match has no Helper sequential run.", ephemeral=hidden)
        return
    live: HelperSequentialJob | str = "No Helper job yet."
    raw_live = None
    if run.job_id:
        async with helper_session() as session:
            outcome = await helper_client().read(session, run.job_id)
            if export:
                try:
                    raw_live = await helper_client().read_raw(session, run.job_id)
                except (aiohttp.ClientError, TimeoutError) as error:
                    raw_live = f"Helper could not be reached: {error!r}"
        match outcome:
            case HelperSequentialJob():
                live = outcome
            case HelperJobNotFound():
                live = "⚠️ Helper no longer has this job."
            case HelperTrackingFailure(reason=reason):
                live = f"⚠️ Helper unreachable: {reason}"
    clan_tags = {run.host_clan_tag}
    if current_clan := match.host_clans[_start_side(run)]:
        clan_tags.add(current_clan)
    names = await resources.resource_clan_names(clan_tags)
    checks, link = await run_checks(bot, run, match, names)
    embed = ui.status_embed(run, match, checks, live, link, names[run.host_clan_tag])
    if not export:
        await ctx.send(embed=embed, ephemeral=hidden)
        return
    runs = await HelperSequentialRun.find({"match_id": match.id}).sort("created_at").to_list()
    dump = {"runs": [item.model_dump(mode="json") for item in runs], "live_helper_response": raw_live}
    file = memory_file(json.dumps(dump, indent=2).encode(), f"helper-run-{run.id}.json")
    await ctx.send(embed=embed, file=file, ephemeral=hidden)


async def list_page(state: str, clan: str | None, page: int | str) -> tuple[ipy.Embed, list[ipy.ActionRow], int]:
    query: dict = {} if clan is None else {"host_clan_tag": clan}
    match state:
        case "open" | "attention":
            query["open"] = True
        case "uncertain":
            query |= {"open": True, "state": {"$in": ["CREATING", "UNCERTAIN"]}}
        case "failed":
            query |= {"open": False, "job_status": {"$in": ["failed", "cancelled"]}}
    runs = await HelperSequentialRun.find(query).sort("-created_at").to_list()
    now = time.time()
    if state == "attention":
        runs = [run for run in runs if run.state != "ACTIVE" or not is_tracked(run, now)]
    entries: list[HelperSequentialRun | ClanChatReset] = [*runs, *await chat_reset.list_resets(state, clan)]
    entries.sort(key=lambda entry: entry.created_at, reverse=True)
    page_count = (len(entries) + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE
    total_pages = max(1, page_count)
    page = (clamp_page(page + 1, total_pages) if isinstance(page, int) else parse_page_number(page, page_count)) - 1
    shown = entries[page * LIST_PAGE_SIZE:(page + 1) * LIST_PAGE_SIZE]
    names = await resources.resource_clan_names({
        entry.host_clan_tag if isinstance(entry, HelperSequentialRun) else entry.clan_tag for entry in shown})
    lines = [
        ui.list_line(entry, now, names[entry.host_clan_tag]) if isinstance(entry, HelperSequentialRun)
        else chat_reset.list_line(entry, names[entry.clan_tag])
        for entry in shown
    ]
    return ui.list_embed(lines), [ui.list_components(page, total_pages, state, clan, empty=not entries)], total_pages


async def close_runs_for_thread(thread_id: str) -> bool:
    all_closed = True
    for run in await HelperSequentialRun.find({"thread_id": thread_id, "open": True}).to_list():
        async with _RUN_LOCKS.setdefault(run.id, anyio.Lock()):
            current = await HelperSequentialRun.get(run.id)
            if current is None or not current.open:
                continue
            if current.job_id:
                if not await _cancel_deleted_thread_job(current):
                    all_closed = False
                    continue
                reason = "The match thread was deleted."
            else:
                # Without the thread nobody can adopt the job, so close the record as Discard in
                # /match helper recover would. Helper refuses a new job in a clan that still has one open.
                logging.warning("Deleted thread %s had an unconfirmed Helper run %s", thread_id, current.id)
                reason = ("The match thread was deleted before Helper confirmed the job. "
                          "Helper may still be hosting; check in game.")
            if not await close_run(current, reason):
                latest = await HelperSequentialRun.get(current.id)
                if latest is None or latest.open:
                    all_closed = False
    return all_closed


async def _cancel_deleted_thread_job(run: HelperSequentialRun) -> bool:
    assert run.job_id is not None
    client = helper_client()
    async with helper_session() as session:
        job = await client.read(session, run.job_id)
        if isinstance(job, HelperJobNotFound) or (
            isinstance(job, HelperSequentialJob) and job.id == run.job_id and job.status in TERMINAL_JOB_STATUSES
        ):
            return True
        try:
            await client.cancel(session, run.job_id)
        except (aiohttp.ClientError, TimeoutError):
            logging.exception("Helper job %s could not be cancelled after its thread was deleted", run.job_id)
            await record_event(run, "cancel_failed", "thread deleted")
            return False
        job = await client.read(session, run.job_id)
    return isinstance(job, HelperJobNotFound) or (
        isinstance(job, HelperSequentialJob) and job.id == run.job_id and job.status in TERMINAL_JOB_STATUSES
    )
