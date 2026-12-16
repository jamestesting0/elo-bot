"""Host a single-district Helper practice retry using a Retry Card (or auto-buying one with tokens)."""
import asyncio  # noqa: ANYIO_OK - watchers are interactions.py runtime tasks, like chat resets
from datetime import datetime
import logging
import time
from typing import Literal, Protocol, assert_never

import aiohttp
import interactions as ipy
from beanie import PydanticObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, LOADING_EMOJI
from elo_bot.config.game import RETRY_CLAN_SUFFIX
from elo_bot.config.ids import BOT_ID, ELO_BLACKLIST_ROLE, GUILD_IDS, LVL2_ROLES
from elo_bot.core.finals import FinalError
from elo_bot.core.raid_weekend import is_raid_weekend
from elo_bot.core.token_items import ITEMS, TokenItem
from elo_bot.db import BaseLayout, Clan, Match, Player
from elo_bot.db.practice_retry_models import PracticeRetry
from elo_bot.db.token_models import TokenWallet
from elo_bot.discord.embeds import embed_edit_payload
from elo_bot.discord.interactions import confirm_prompt
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.features.base_store.models import numeric_base_store_slot
from elo_bot.features.base_store.preparation import BASE_STORE_RESERVATION_LOCK
from elo_bot.features.base_store.repository import sync_base_store_slots
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.hosting.autostart_clans import available_autostart_clans
from elo_bot.features.hosting.practice_retry_ui import (
    PRACTICE_WINDOW_SECONDS,
    RetryEligibility,
    active_controls,
    cancel_button,
    check_match_retry_eligibility,
    confirmation_prompt_text,
    ended_embed,
    failure_embed,
    failure_text,
    plan_retry_payment,
    preferred_retry_clan,
    progress_embed,
    ready_embed,
    uncertain_embed,
    uncertain_text,
)
from elo_bot.features.hosting.war import helper_reinvite
from elo_bot.features.hosting.war.helper_host_job import FIRST_DISTRICT_SETUP
from elo_bot.features.matches.base_history import helper_assignment
from elo_bot.features.matches.resources import (
    available_resource_clans_text,
    free_clan,
    try_reserve_resource_clan,
)
from elo_bot.features.tokens.receipts import receipt, write_receipt
from elo_bot.features.tokens.wallets import ensure_wallet
from elo_bot.integrations.helper_api import (
    HelperEta,
    HelperEtaFailure,
    HelperEtaReader,
    HelperHostWarMatchPayload,
    HelperJob,
    HelperJobCanceller,
    HelperJobCreateAcceptedInvalid,
    HelperJobCreateConflict,
    HelperJobCreateRejected,
    HelperJobCreateRequest,
    HelperJobCreateUnavailable,
    HelperJobCreated,
    HelperJobCreator,
    HelperJobPoller,
    HelperJobStatus,
    HelperTrackingFailure,
)

_HELPER_TIMEOUT = aiohttp.ClientTimeout(total=30)
_WATCHERS: dict[PydanticObjectId, asyncio.Task[None]] = {}
_STARTED_HERE: set[PydanticObjectId] = set()


class _ClanTaken(Exception):
    pass


class PracticeRetryRuntime(Protocol):
    bot: ipy.Client
    helper_api_base_url: str
    helper_api_key: str


async def _resolve_helper_base_link(match: Match, eligibility: RetryEligibility) -> str:
    """Use the catalog layout's current link if the Helper base was renewed since the match."""
    assignment = helper_assignment(match, eligibility.opponent_index, eligibility.district_index)
    if assignment is not None:
        layout = await BaseLayout.get(assignment.layout_id)
        if layout is not None and layout.quality != "Private" and layout.link:
            return layout.link
    return eligibility.base.link


async def _fetch_thread_message(bot: ipy.Client | None, record: PracticeRetry) -> ipy.Message | None:
    if bot is None or record.message_id is None:
        return None
    try:
        channel = await bot.fetch_channel(int(record.thread_id))
        return await channel.fetch_message(int(record.message_id)) if channel is not None else None
    except (ipy.errors.HTTPException, TypeError):
        return None


async def _edit_thread_embed(message: ipy.Message | None, *, embed: ipy.Embed, components: object) -> None:
    if message is None:
        return
    try:
        await edit_channel_message(message, embed=embed_edit_payload(embed), components=components)
    except ipy.errors.HTTPException:
        logging.warning("Unable to update practice retry thread message %s", message.id, exc_info=True)


async def _check_preconditions(
        runtime: PracticeRetryRuntime, ctx: ipy.SlashContext, district: str,
) -> tuple[Match, RetryEligibility, Player, TokenWallet, float]:
    if ctx.guild_id not in GUILD_IDS:
        raise FinalError("Use `/match retry` in the server.")
    if ctx.author.has_role(ELO_BLACKLIST_ROLE):
        raise FinalError("You can't use Retry Cards while Elo access is restricted.")
    if is_raid_weekend() and runtime.bot.user is not None and int(runtime.bot.user.id) == BOT_ID:
        raise FinalError("Practice retries are unavailable during Raid Weekend.")

    caller_id = str(ctx.author.id)
    match = await Match.find_one({"thread": str(ctx.channel_id)})
    eligibility = check_match_retry_eligibility(match, caller_id, district)
    if isinstance(eligibility, str):
        raise FinalError(eligibility)
    assert match is not None

    player = await Player.find_one({"user_id": caller_id})
    if player is None or not player.tag:
        raise FinalError("You must be registered with a Clash account to practice a district.")

    if await PracticeRetry.find_one(
        {"match_id": match.id, "user_id": caller_id, "district": district, "consumes_limit": True},
    ):
        raise FinalError(f"You have already retried **{district}** in this match.")
    if active := await PracticeRetry.find_one({"user_id": caller_id, "open": True}):
        raise FinalError(
            f"You already have an active practice retry in **{active.clan_name}**. "
            "Finish it before starting another."
        )

    wallet = await ensure_wallet(caller_id)
    payment = plan_retry_payment(wallet)
    if isinstance(payment, str):
        raise FinalError(payment)

    preferred = preferred_retry_clan(match, eligibility.caller_index)
    clans = await available_autostart_clans(runtime.bot, live=False, preferred=preferred)
    if not clans:
        raise FinalError(
            f"There are no available Helper clans right now.\n\n{await available_resource_clans_text()}",
        )

    eta = await HelperEtaReader(runtime.helper_api_base_url, runtime.helper_api_key, "host_war_match").read()
    match eta:
        case HelperEtaFailure(reason=reason):
            raise FinalError(reason)
        case HelperEta(estimate_start_at=None):
            raise FinalError("Helper availability cannot be estimated because no devices are connected.")
        case HelperEta(estimate_start_at=estimate_start_at):
            return match, eligibility, player, wallet, estimate_start_at
        case unreachable:
            assert_never(unreachable)


async def _claim_retry(
        bot: ipy.Client, match: Match, eligibility: RetryEligibility, wallet: TokenWallet,
        player_name: str, action_id: str,
) -> PracticeRetry:
    """Atomically reserve an Available clan (preferring the match clan), charge payment, and insert PracticeRetry."""
    price = ITEMS[TokenItem.RETRY].price
    user_id = wallet.user_id
    district = eligibility.district
    preferred = preferred_retry_clan(match, eligibility.caller_index)

    async with BASE_STORE_RESERVATION_LOCK:
        candidates = await available_autostart_clans(bot, live=False, preferred=preferred)
        if not candidates:
            raise FinalError(f"There are no available Helper clans right now.\n\n{await available_resource_clans_text()}")
        slots_by_clan = await sync_base_store_slots(bot=bot)

        for clan_tag in candidates:
            free_slots = slots_by_clan.get(clan_tag, [])
            if not free_slots:
                continue
            reservation = await try_reserve_resource_clan(clan_tag)
            if reservation is None:
                continue
            slot = numeric_base_store_slot(free_slots[0])
            try:
                async def claim(session) -> PracticeRetry:
                    current_match = await Match.get(match.id, session=session)
                    fresh = check_match_retry_eligibility(current_match, user_id, district)
                    if isinstance(fresh, str):
                        raise FinalError(fresh)
                    clan = await Clan.get_pymongo_collection().find_one(
                        {"tag": clan_tag, "availability_str": "Available"}, session=session,
                    )
                    if clan is None:
                        raise _ClanTaken
                    now = int(datetime.now().timestamp())
                    ts = ipy.Timestamp.fromtimestamp(now).format(ipy.TimestampStyles.RelativeTime)
                    hold = f"<#{match.thread}> <@{user_id}> {ts}{RETRY_CLAN_SUFFIX}"

                    wallets = TokenWallet.get_pymongo_collection()
                    card_taken = await wallets.find_one_and_update(
                        {"_id": wallet.id, "user_id": user_id, f"inventory.{TokenItem.RETRY}": {"$gte": 1}},
                        {"$inc": {f"inventory.{TokenItem.RETRY}": -1, "version": 1}},
                        return_document=ReturnDocument.AFTER, session=session,
                    )
                    if card_taken is not None:
                        payment_kind: Literal["card", "tokens"] = "card"
                    else:
                        payment_kind = "tokens"
                        await write_receipt(
                            session,
                            receipt(
                                f"retry-buy:{wallet.id}:{action_id}", wallet.id, user_id, -price,
                                kind="purchase", item=TokenItem.RETRY, item_quantity=1,
                            ),
                        )

                    held = await Clan.get_pymongo_collection().update_one(
                        {"tag": clan_tag, "availability_str": "Available"},
                        {"$set": {"availability_str": hold}},
                        session=session,
                    )
                    if held.matched_count != 1:
                        raise _ClanTaken

                    record = PracticeRetry(
                        id=PydanticObjectId(),
                        match_id=match.id,
                        match_token=str(match.token),
                        thread_id=str(match.thread),
                        user_id=user_id,
                        player_name=player_name,
                        wallet_id=wallet.id,
                        district=district,
                        clan_tag=clan_tag,
                        clan_name=clan["name"],
                        slot=slot,
                        hold=hold,
                        payment_kind=payment_kind,
                        payment_price=price,
                        payment_key=action_id,
                    )
                    await PracticeRetry.get_pymongo_collection().insert_one(
                        record.model_dump(by_alias=True), session=session,
                    )
                    return record

                try:
                    record = await transaction(claim)
                except _ClanTaken:
                    continue
                except DuplicateKeyError as error:
                    if await PracticeRetry.find_one(
                        {"match_id": match.id, "user_id": user_id, "district": district, "consumes_limit": True},
                    ):
                        raise FinalError(f"You have already retried **{district}** in this match.") from error
                    raise FinalError("You already have an active practice retry. Finish it first.") from error
                _STARTED_HERE.add(record.id)
                return record
            finally:
                reservation.release()

    raise FinalError(f"There are no available Helper clans right now.\n\n{await available_resource_clans_text()}")


async def _refund_and_close(
        record: PracticeRetry,
        state: Literal["FAILED", "CANCELLED"],
        job_status: HelperJobStatus | None = None,
        last_event: str | None = None,
) -> bool:
    """Idempotently refund payment, restore the district retry allowance, and release the clan hold."""
    now = time.time()

    async def refund(session) -> bool:
        updated = await PracticeRetry.get_pymongo_collection().update_one(
            {"_id": record.id, "open": True, "refunded": False},
            {"$set": {
                "state": state, "open": False, "consumes_limit": False, "refunded": True,
                "finished_at": now, "job_status": job_status or record.job_status,
                "last_event": last_event or record.last_event,
            }},
            session=session,
        )
        if updated.modified_count != 1:
            return False
        if record.payment_kind == "card":
            await TokenWallet.get_pymongo_collection().update_one(
                {"_id": record.wallet_id},
                {"$inc": {f"inventory.{TokenItem.RETRY}": 1, "version": 1}},
                session=session,
            )
        else:
            await write_receipt(
                session,
                receipt(
                    f"retry-refund:{record.wallet_id}:{record.payment_key}",
                    record.wallet_id, record.user_id, record.payment_price,
                    kind="refund", item=TokenItem.RETRY, item_quantity=1,
                ),
                allow_debt=True,
            )
        return True

    changed = await transaction(refund)
    await free_clan(record.clan_tag, expected_availability=record.hold)
    record.state = state
    record.open = False
    record.consumes_limit = False
    record.refunded = True
    record.finished_at = now
    return changed


async def _mark_uncertain(record: PracticeRetry, *, detail: str, message: ipy.Message | None = None) -> None:
    expires_at = record.expires_at or (time.time() + PRACTICE_WINDOW_SECONDS)
    await PracticeRetry.get_pymongo_collection().update_one(
        {"_id": record.id, "open": True},
        {"$set": {"state": "UNCERTAIN", "expires_at": expires_at}},
    )
    record.state = "UNCERTAIN"
    record.expires_at = expires_at
    await _edit_thread_embed(message, embed=uncertain_embed(record, detail), components=[])


async def _mark_active(
        record: PracticeRetry, *, finished_at: float | None = None, message: ipy.Message | None = None,
) -> None:
    now = time.time()
    expires_at = (finished_at or now) + PRACTICE_WINDOW_SECONDS
    if expires_at <= now:
        await _close_without_refund(record, state="SUCCEEDED", job_status="succeeded")
        await _edit_thread_embed(message, embed=ended_embed(record), components=[])
        return
    await PracticeRetry.get_pymongo_collection().update_one(
        {"_id": record.id, "open": True},
        {"$set": {"state": "ACTIVE", "job_status": "succeeded", "expires_at": expires_at}},
    )
    record.state = "ACTIVE"
    record.job_status = "succeeded"
    record.expires_at = expires_at
    await _edit_thread_embed(message, embed=ready_embed(record), components=[active_controls(record.id)])


async def _close_without_refund(
        record: PracticeRetry, *, state: Literal["SUCCEEDED", "UNCERTAIN"], job_status: HelperJobStatus | None = None,
) -> bool:
    now = time.time()
    updates: dict = {"state": state, "open": False, "finished_at": now}
    if job_status is not None:
        updates["job_status"] = job_status
    result = await PracticeRetry.get_pymongo_collection().update_one(
        {"_id": record.id, "open": True}, {"$set": updates},
    )
    await free_clan(record.clan_tag, expected_availability=record.hold)
    record.state = state
    record.open = False
    record.finished_at = now
    return result.modified_count == 1


async def _cancel_helper_job(runtime: PracticeRetryRuntime, job_id: str) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
            await HelperJobCanceller(runtime.helper_api_base_url, runtime.helper_api_key).cancel(session, job_id)
    except (aiohttp.ClientError, TimeoutError):
        return False
    return True


async def start_practice_retry(runtime: PracticeRetryRuntime, ctx: ipy.SlashContext, district: str) -> None:
    await ctx.defer(ephemeral=True)
    try:
        match, eligibility, player, wallet, estimate_start_at = await _check_preconditions(runtime, ctx, district)
    except FinalError as error:
        await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
        return

    payment = plan_retry_payment(wallet)
    if isinstance(payment, str):
        await ctx.send(f"{ERROR_EMOJI} {payment}", ephemeral=True)
        return

    prompt_text = confirmation_prompt_text(district, payment, estimate_start_at, time.time())
    confirm_label = "Buy & Retry" if payment.kind == "tokens" else "Confirm"
    used = await confirm_prompt(ctx, prompt_text, confirm_label=confirm_label)
    if used is None:
        return

    try:
        player_name = str(getattr(ctx.author, "display_name", "") or "")
        record = await _claim_retry(runtime.bot, match, eligibility, wallet, player_name, str(ctx.id))
    except FinalError as error:
        await used.edit_origin(content=f"{ERROR_EMOJI} {error}", components=[])
        return

    base_link = await _resolve_helper_base_link(match, eligibility)
    request = HelperJobCreateRequest(
        job_type="host_war_match",
        requested_by=record.user_id,
        payload=HelperHostWarMatchPayload(
            host_clan_tag=record.clan_tag,
            player_tag=player.tag,
            base_links=[base_link],
            slot=record.slot,
        ),
    )
    async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
        created = await HelperJobCreator(runtime.helper_api_base_url, runtime.helper_api_key).create(session, request)

    match created:
        case HelperJobCreated(id=job_id):
            await PracticeRetry.get_pymongo_collection().update_one(
                {"_id": record.id, "open": True},
                {"$set": {"state": "QUEUED", "job_id": job_id, "job_status": "queued"}},
            )
            record.state = "QUEUED"
            record.job_id = job_id
            record.job_status = "queued"
            try:
                message = await ctx.channel.send(
                    embed=progress_embed(record, "queued", None),
                    components=[cancel_button(record.id)],
                )
            except ipy.errors.HTTPException:
                logging.exception("Unable to post thread embed for practice retry %s", record.id)
                _start_watcher(runtime, record, None)
                await used.edit_origin(
                    content=(
                        f"{IMPORTANT_EMOJI} Practice retry queued in **{record.clan_name}**, "
                        "but the thread message could not be posted."
                    ),
                    components=[],
                )
                return
            await PracticeRetry.get_pymongo_collection().update_one(
                {"_id": record.id}, {"$set": {"message_id": str(message.id)}},
            )
            record.message_id = str(message.id)
            _start_watcher(runtime, record, message)
            await used.edit_origin(
                content=f"{LOADING_EMOJI} Practice retry queued. Progress is posted in this thread.",
                components=[],
            )
        case HelperJobCreateRejected(error=error):
            reason = f"Helper rejected the practice request: {error}" if error else "Helper rejected the practice request."
            await _refund_and_close(record, "FAILED")
            await used.edit_origin(content=failure_text(record, reason), components=[])
        case HelperJobCreateConflict(error=error):
            reason = f"Helper could not start the practice request: {error}"
            await _refund_and_close(record, "FAILED")
            await used.edit_origin(content=failure_text(record, reason), components=[])
        case HelperJobCreateAcceptedInvalid():
            detail = "Helper accepted the request, but its job ID could not be confirmed."
            await _mark_uncertain(record, detail=detail)
            await used.edit_origin(content=uncertain_text(record, detail), components=[])
        case HelperJobCreateUnavailable():
            detail = "Helper's response could not be confirmed."
            await _mark_uncertain(record, detail=detail)
            await used.edit_origin(content=uncertain_text(record, detail), components=[])
        case unreachable:
            assert_never(unreachable)


def _start_watcher(runtime: PracticeRetryRuntime, record: PracticeRetry, message: ipy.Message | None) -> None:
    task = asyncio.create_task(_watch(runtime, record, message), name=f"practice_retry:{record.id}")
    _WATCHERS[record.id] = task
    task.add_done_callback(lambda done: _watcher_finished(record.id, done))


def _watcher_finished(record_id: PydanticObjectId, task: asyncio.Task[None]) -> None:
    if _WATCHERS.get(record_id) is task:
        del _WATCHERS[record_id]
    if not task.cancelled() and task.exception() is not None:
        logging.error("Practice retry watcher %s stopped", task.get_name(), exc_info=task.exception())


async def _watch(runtime: PracticeRetryRuntime, record: PracticeRetry, message: ipy.Message | None) -> None:
    assert record.job_id is not None

    async def update(job: HelperJob) -> None:
        last_event = job.events[-1].message if job.events else None
        setup_started = record.setup_started or any(FIRST_DISTRICT_SETUP.match(event.message) for event in job.events)
        if (job.status, last_event, setup_started) == (record.job_status, record.last_event, record.setup_started):
            return
        await PracticeRetry.get_pymongo_collection().update_one(
            {"_id": record.id, "open": True},
            {"$set": {"job_status": job.status, "last_event": last_event, "setup_started": setup_started}},
        )
        record.job_status = job.status
        record.last_event = last_event
        record.setup_started = setup_started
        if job.status in {"queued", "running"}:
            controls = [] if setup_started else [cancel_button(record.id)]
            await _edit_thread_embed(message, embed=progress_embed(record, job.status, last_event), components=controls)

    async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
        outcome = await HelperJobPoller(runtime.helper_api_base_url, runtime.helper_api_key).wait(
            session, record.job_id, update,
        )

    match outcome:
        case HelperJob(status="succeeded", finished_at=finished_at):
            await _mark_active(record, finished_at=finished_at, message=message)
        case HelperJob(status="cancelled"):
            await _refund_and_close(record, "CANCELLED", job_status="cancelled")
            await _edit_thread_embed(
                message, embed=failure_embed(record, "Practice retry cancelled.", cancelled=True), components=[],
            )
        case HelperJob(status="failed", error=error, events=events):
            detail = error or "Helper did not provide an error."
            last = events[-1].message if events else None
            await _refund_and_close(record, "FAILED", job_status="failed", last_event=last)
            punctuation = "" if detail.endswith((".", "!", "?")) else "."
            await _edit_thread_embed(
                message, embed=failure_embed(record, f"Practice setup failed: {detail}{punctuation}"), components=[],
            )
        case HelperTrackingFailure(reason=reason):
            await _mark_uncertain(record, detail=f"Could not monitor Helper job `{record.job_id}`: {reason}", message=message)
        case HelperJob():
            await _mark_uncertain(
                record, detail=f"Helper job `{record.job_id}` stopped in an unexpected state.", message=message,
            )
        case unreachable:
            assert_never(unreachable)


async def cancel_practice_retry(
        runtime: PracticeRetryRuntime, ctx: ipy.ComponentContext, record_id: PydanticObjectId,
) -> None:
    await ctx.defer(ephemeral=True)
    record = await PracticeRetry.get(record_id)
    if record is None or not record.open or record.state != "QUEUED" or record.job_id is None:
        await ctx.send(f"{ERROR_EMOJI} This practice job is no longer cancellable.", ephemeral=True)
        return
    if str(ctx.author.id) != record.user_id and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
        return
    if record.setup_started:
        await ctx.send(f"{ERROR_EMOJI} Helper has already started setting up this base.", ephemeral=True)
        return
    if not await _cancel_helper_job(runtime, record.job_id):
        await ctx.send(f"{ERROR_EMOJI} Helper could not confirm cancellation. Tracking will continue.", ephemeral=True)
        return
    await ctx.send(
        f"{IMPORTANT_EMOJI} Cancellation requested. Your payment will be refunded once Helper stops.",
        ephemeral=True,
    )


async def finish_practice_retry(ctx: ipy.ComponentContext, record_id: PydanticObjectId) -> None:
    record = await PracticeRetry.get(record_id)
    if record is None:
        await ctx.send(f"{ERROR_EMOJI} This practice session has already ended.", ephemeral=True)
        return
    if str(ctx.author.id) != record.user_id and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
        return
    await ctx.defer(edit_origin=True)
    if not record.open or record.state != "ACTIVE":
        await ctx.edit_origin(embed=embed_edit_payload(ended_embed(record)), components=[])
        return
    await _close_without_refund(record, state="SUCCEEDED")
    await ctx.edit_origin(embed=embed_edit_payload(ended_embed(record)), components=[])


async def reinvite_practice_retry(
        runtime: PracticeRetryRuntime, ctx: ipy.ComponentContext, record_id: PydanticObjectId,
) -> None:
    await ctx.defer(ephemeral=True)
    record = await PracticeRetry.get(record_id)
    if record is None or not record.open or record.state != "ACTIVE":
        await ctx.send(f"{ERROR_EMOJI} This practice session has already ended.", ephemeral=True)
        return
    if str(ctx.author.id) != record.user_id:
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
        return
    clan = await Clan.find_one({"tag": record.clan_tag, "availability_str": record.hold})
    if clan is None:
        await _close_without_refund(record, state="SUCCEEDED")
        message = await _fetch_thread_message(runtime.bot, record)
        await _edit_thread_embed(message, embed=ended_embed(record), components=[])
        await ctx.send(f"{ERROR_EMOJI} **{record.clan_name}** is no longer reserved for this practice.", ephemeral=True)
        return
    player = await Player.find_one({"user_id": record.user_id})
    if player is None or not player.tag:
        await ctx.send(f"{ERROR_EMOJI} Player not found in database.", ephemeral=True)
        return
    await helper_reinvite.kick_and_reinvite(
        runtime,
        ctx,
        helper_reinvite.HelperReinviteRequest(
            requested_by=record.user_id,
            host_clan_tag=record.clan_tag,
            player_tag=player.tag,
        ),
    )


async def sweep_expired_practice_retries(bot: ipy.Client | None = None) -> None:
    now = time.time()
    expired = await PracticeRetry.find({"open": True, "expires_at": {"$lte": now}}).to_list()
    for record in expired:
        final_state: Literal["SUCCEEDED", "UNCERTAIN"] = "SUCCEEDED" if record.state == "ACTIVE" else "UNCERTAIN"
        await _close_without_refund(record, state=final_state)
        message = await _fetch_thread_message(bot, record)
        await _edit_thread_embed(message, embed=ended_embed(record), components=[])


async def resume_practice_retries(runtime: PracticeRetryRuntime) -> None:
    """Reconcile practice retries left open across a bot restart."""
    await sweep_expired_practice_retries(runtime.bot)
    pending = await PracticeRetry.find({"open": True, "state": {"$in": ["CREATING", "QUEUED"]}}).to_list()
    if not pending:
        return
    async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
        poller = HelperJobPoller(runtime.helper_api_base_url, runtime.helper_api_key)
        for record in pending:
            if record.id in _STARTED_HERE:
                continue
            message = await _fetch_thread_message(runtime.bot, record)
            if record.job_id is None:
                expires_at = record.created_at + PRACTICE_WINDOW_SECONDS
                if expires_at <= time.time():
                    await _close_without_refund(record, state="UNCERTAIN")
                    await _edit_thread_embed(message, embed=ended_embed(record), components=[])
                else:
                    record.expires_at = expires_at
                    await _mark_uncertain(record, detail="The bot restarted before Helper confirmed the job.", message=message)
                continue
            outcome = await poller.read(session, record.job_id)
            match outcome:
                case HelperJob(status="succeeded", finished_at=finished_at):
                    await _mark_active(record, finished_at=finished_at, message=message)
                case HelperJob(status="cancelled"):
                    await _refund_and_close(record, "CANCELLED", job_status="cancelled")
                    await _edit_thread_embed(
                        message, embed=failure_embed(record, "Practice retry cancelled.", cancelled=True), components=[],
                    )
                case HelperJob(status="failed", error=error, events=events):
                    detail = error or "Helper did not provide an error."
                    last = events[-1].message if events else None
                    await _refund_and_close(record, "FAILED", job_status="failed", last_event=last)
                    punctuation = "" if detail.endswith((".", "!", "?")) else "."
                    await _edit_thread_embed(
                        message,
                        embed=failure_embed(record, f"Practice setup failed: {detail}{punctuation}"),
                        components=[],
                    )
                case HelperJob(status="queued" | "running"):
                    _start_watcher(runtime, record, message)
                case HelperTrackingFailure():
                    await _mark_uncertain(
                        record, detail="The bot restarted and could not check the Helper job.", message=message,
                    )
                case unreachable:
                    assert_never(unreachable)


async def release_practice_retries_for_thread(thread_id: str) -> None:
    """Release any active practice clan holds belonging to a deleted match thread."""
    records = await PracticeRetry.find({"thread_id": thread_id, "open": True}).to_list()
    for record in records:
        if record.state in {"ACTIVE", "UNCERTAIN"}:
            final_state: Literal["SUCCEEDED", "UNCERTAIN"] = "SUCCEEDED" if record.state == "ACTIVE" else "UNCERTAIN"
            await _close_without_refund(record, state=final_state)
