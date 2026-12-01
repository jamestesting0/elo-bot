"""Reset a host clan's chat through Helper while the clan is held out of match use.

Helper posts 1 to 100 in clan chat. Scoring finds challenges by scrolling that chat, so the clan must not host a
match during the reset: the reset claims an Available clan with its own availability text and frees it at the end.
A reset gets one try. Every ending, including a failure or a bot restart, frees the clan and closes the record.
"""
import asyncio  # noqa: ANYIO_OK - watchers are interactions.py runtime tasks, like the sequential run watchers
from datetime import datetime
import json
import logging
import time
from typing import Protocol, assert_never

import aiohttp
import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.emojis import CROSS_EMOJI, ERROR_EMOJI, IMPORTANT_EMOJI, LOADING_EMOJI, SUCCESS_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.db import Clan
from elo_bot.db.chat_reset_models import ClanChatReset
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.files import memory_file
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.features.hosting.helper_progress import HelperProgressEdits
from elo_bot.features.matches.resources import resource_clan_name, try_reserve_resource_clan
from elo_bot.integrations.helper_api import (
    HelperJob,
    HelperJobCanceller,
    HelperJobCreateAcceptedInvalid,
    HelperJobCreateConflict,
    HelperJobCreateRejected,
    HelperJobCreateRequest,
    HelperJobCreateUnavailable,
    HelperJobCreated,
    HelperJobEvent,
    HelperJobCreator,
    HelperJobPoller,
    HelperJobStatus,
    HelperResetClanChatPayload,
    HelperResetClanChatResult,
    HelperTrackingFailure,
)

CANCEL_PREFIX = "clan_chat_reset_cancel"
_HELPER_TIMEOUT = aiohttp.ClientTimeout(total=30)
_WATCHERS: dict[PydanticObjectId, asyncio.Task[None]] = {}
_STARTED_HERE: set[PydanticObjectId] = set()


class ChatResetRuntime(Protocol):
    helper_api_base_url: str
    helper_api_key: str


async def start_chat_reset(runtime: ChatResetRuntime, ctx: ipy.SlashContext, clan_tag: str) -> None:
    await ctx.defer(ephemeral=True)
    name = await resource_clan_name(clan_tag)
    record = await _hold_clan(clan_tag, name, str(ctx.author.id), str(ctx.channel_id))
    if record is None:
        await ctx.send(f"{ERROR_EMOJI} **{name}** is not available. Reset its chat once no match is using it.",
                       ephemeral=True)
        return
    if (refusal := await _queue_job(runtime, record)) is not None:
        await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
        return
    try:
        message = await ctx.channel.send(_progress_text(record, "queued", []), components=_cancel_button(record))
    except ipy.errors.HTTPException:
        logging.exception("Unable to post the progress of clan chat reset %s", record.id)
        _start_watcher(runtime, record, None)
        await ctx.send(f"{IMPORTANT_EMOJI} The chat reset is queued and tracked, but its progress message could not "
                       f"be posted. **{name}** becomes available when the reset ends.", ephemeral=True)
        return
    _start_watcher(runtime, record, message)
    await record.set({"message_id": str(message.id)})
    await ctx.send(f"{LOADING_EMOJI} Chat reset queued. Progress is posted in this channel.", ephemeral=True)


async def cancel_chat_reset(runtime: ChatResetRuntime, ctx: ipy.ComponentContext, record_id: PydanticObjectId) -> None:
    await ctx.defer(ephemeral=True)
    record = await ClanChatReset.get(record_id)
    if record is None or not record.open or record.job_id is None:
        await ctx.send(f"{ERROR_EMOJI} This chat reset has already ended.", ephemeral=True)
        return
    if not await _cancel_job(runtime, record.job_id):
        await ctx.send(f"{ERROR_EMOJI} Helper could not confirm the cancellation request. Tracking will continue.",
                       ephemeral=True)
        return
    await ctx.send(f"{IMPORTANT_EMOJI} Cancellation requested. The progress message updates once Helper stops.",
                   ephemeral=True)


async def resume_chat_resets(runtime: ChatResetRuntime, bot: ipy.Client) -> None:
    """Stop the resets a previous process left open and free their clans. Runs once at startup."""
    for record in await ClanChatReset.find({"open": True}).to_list():
        if record.id in _STARTED_HERE:
            # A command can start a reset while startup is still running; its own watcher follows it.
            continue
        name = record.clan_name
        if record.job_id is None:
            await _finish(record, f"{IMPORTANT_EMOJI} The bot restarted before Helper queued the **{name}** chat "
                                  f"reset. **{name}** is available again.")
            continue
        if await _cancel_job(runtime, record.job_id):
            content = (f"{IMPORTANT_EMOJI} The bot restarted, so the **{name}** chat reset was stopped. "
                       f"**{name}** is available again.")
            await _finish(record, content, "cancelled")
        else:
            content = (f"{ERROR_EMOJI} The bot restarted and Helper did not confirm stopping job `{record.job_id}`. "
                       f"The reset is treated as failed and **{name}** is available again.")
            await _finish(record, content)
        if (message := await _progress_message(bot, record)) is None:
            continue
        try:
            await edit_channel_message(message, content=content, components=[])
        except ipy.errors.HTTPException:
            logging.exception("Unable to publish the stop of clan chat reset %s", record.id)


async def list_resets(state: str, clan_tag: str | None) -> list[ClanChatReset]:
    """The resets matching a `/match helper list` state, newest first."""
    query: dict = {} if clan_tag is None else {"clan_tag": clan_tag}
    match state:
        case "open" | "attention":
            query["open"] = True
        case "uncertain":
            query |= {"open": True, "job_id": None}
        case "failed":
            query |= {"open": False, "job_status": {"$ne": "succeeded"}}
    resets = await ClanChatReset.find(query).sort("-created_at").to_list()
    if state == "attention":
        resets = [record for record in resets if not _is_watched(record)]
    return resets


def list_line(record: ClanChatReset, clan_name: str) -> str:
    flag = "⚠️ " if record.open and not _is_watched(record) else ""
    return (f"{flag}**Chat Reset** <#{record.channel_id}> · **{clan_name}** · {'open' if record.open else 'ended'} · "
            f"Helper {record.job_status or '-'} · {record.last_event or '-'} · started {_relative(record.created_at)}")


async def status(runtime: ChatResetRuntime, bot: ipy.Client, ctx: ipy.SlashContext, clan_tag: str, *,
                 export: bool, hidden: bool) -> None:
    record = await ClanChatReset.find({"clan_tag": clan_tag}).sort("-created_at").first_or_none()
    if record is None:
        await ctx.send(f"{ERROR_EMOJI} **{await resource_clan_name(clan_tag)}** has no chat reset.", ephemeral=hidden)
        return
    live: HelperJob | HelperTrackingFailure | None = None
    if record.job_id is not None:
        async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
            live = await HelperJobPoller(runtime.helper_api_base_url, runtime.helper_api_key).read(
                session, record.job_id)
    clan = await Clan.find_one(Clan.tag == clan_tag)
    message = await _progress_message(bot, record)
    embed = _status_embed(record, live, clan.availability_str if clan else None,
                          message.jump_url if message else None)
    if not export:
        await ctx.send(embed=embed, ephemeral=hidden)
        return
    dump = {"reset": record.model_dump(mode="json"),
            "live_helper_job": live.model_dump(mode="json", by_alias=True) if live is not None else None}
    file = memory_file(json.dumps(dump, indent=2).encode(), f"chat-reset-{record.id}.json")
    await ctx.send(embed=embed, file=file, ephemeral=hidden)


async def _cancel_job(runtime: ChatResetRuntime, job_id: str) -> bool:
    try:
        async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
            await HelperJobCanceller(runtime.helper_api_base_url, runtime.helper_api_key).cancel(session, job_id)
    except (aiohttp.ClientError, TimeoutError):
        return False
    return True


async def _queue_job(runtime: ChatResetRuntime, record: ClanChatReset) -> str | None:
    """Ask Helper for the reset and save its job ID. On refusal, free the clan and return why."""
    request = HelperJobCreateRequest(
        job_type="reset_clan_chat", requested_by=record.requested_by,
        payload=HelperResetClanChatPayload(host_clan_tag=record.clan_tag),
    )
    async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
        created = await HelperJobCreator(runtime.helper_api_base_url, runtime.helper_api_key).create(session, request)
    match created:
        case HelperJobCreated(id=job_id):
            await record.set({"job_id": job_id, "job_status": "queued"})
            return None
        # A reset of this clan is already open; follow that job instead of starting another.
        case HelperJobCreateConflict(existing_job_id=job_id, existing_job_status=job_status):
            await record.set({"job_id": job_id, "job_status": job_status})
            return None
        case HelperJobCreateAcceptedInvalid():
            refusal = (f"Helper accepted the chat reset, but its job could not be confirmed. "
                       f"The reset is treated as failed and **{record.clan_name}** is available again.")
        case HelperJobCreateRejected(error=error):
            refusal = f"Helper rejected the chat reset: {error}" if error else "Helper rejected the chat reset."
        case HelperJobCreateUnavailable():
            refusal = "Helper could not queue the chat reset."
        case unexpected:
            assert_never(unexpected)
    await _finish(record, f"{ERROR_EMOJI} {refusal}")
    return refusal


async def _hold_clan(clan_tag: str, name: str, user_id: str, channel_id: str) -> ClanChatReset | None:
    # The in-process reservation keeps a match claim, which reads Available before it writes, from overlapping.
    reservation = await try_reserve_resource_clan(clan_tag)
    if reservation is None:
        return None
    try:
        started = ipy.Timestamp.fromtimestamp(int(datetime.now().timestamp())).format(ipy.TimestampStyles.RelativeTime)
        record = await ClanChatReset(
            clan_tag=clan_tag, clan_name=name, hold=f"Chat reset by <@{user_id}> {started}",
            requested_by=user_id, channel_id=channel_id,
        ).insert()
        _STARTED_HERE.add(record.id)
        write = await Clan.get_pymongo_collection().update_one(
            {"tag": clan_tag, "availability_str": "Available"}, {"$set": {"availability_str": record.hold}},
        )
        if write.matched_count == 0:
            # The clan was never held, so there is no reset to keep in the history.
            await record.delete()
            return None
        return record
    finally:
        reservation.release()


async def _finish(record: ClanChatReset, outcome: str, job_status: HelperJobStatus | None = None) -> None:
    # Compare against the hold so a clan a manager freed, or a match then claimed, is left alone.
    await Clan.get_pymongo_collection().update_one(
        {"tag": record.clan_tag, "availability_str": record.hold}, {"$set": {"availability_str": "Available"}},
    )
    await record.set({"open": False, "finished_at": time.time(), "outcome": outcome,
                      "job_status": job_status or record.job_status})


def _is_watched(record: ClanChatReset) -> bool:
    task = _WATCHERS.get(record.id)
    return task is not None and not task.done()


def _start_watcher(runtime: ChatResetRuntime, record: ClanChatReset, message: ipy.Message | None) -> None:
    task = asyncio.create_task(_watch(runtime, record, message), name=f"clan_chat_reset:{record.id}")
    _WATCHERS[record.id] = task
    task.add_done_callback(lambda done: _watcher_finished(record.id, done))


def _watcher_finished(record_id: PydanticObjectId, task: asyncio.Task[None]) -> None:
    if _WATCHERS.get(record_id) is task:
        del _WATCHERS[record_id]
    if not task.cancelled() and task.exception() is not None:
        logging.error("Clan chat reset watcher %s stopped", task.get_name(), exc_info=task.exception())


async def _watch(runtime: ChatResetRuntime, record: ClanChatReset, message: ipy.Message | None) -> None:
    assert record.job_id is not None
    progress = HelperProgressEdits(_progress_text(record, "queued", []), _cancel_button(record))

    async def update(job: HelperJob) -> None:
        last_event = job.events[-1].message if job.events else None
        if (job.status, last_event) != (record.job_status, record.last_event):
            await record.set({"job_status": job.status, "last_event": last_event})
        if message is None or job.status not in ("queued", "running"):
            return
        await progress.edit(edit_channel_message, message, content=_progress_text(record, job.status, job.events),
                            components=_cancel_button(record))

    async with aiohttp.ClientSession(timeout=_HELPER_TIMEOUT) as session:
        outcome = await HelperJobPoller(runtime.helper_api_base_url, runtime.helper_api_key).wait(
            session, record.job_id, update,
        )
    match outcome:
        case HelperJob():
            content = _outcome_text(record, outcome)
        case HelperTrackingFailure(reason=reason):
            content = (f"{ERROR_EMOJI} Could not monitor Helper job `{record.job_id}`: {reason} "
                       f"The reset is treated as failed and **{record.clan_name}** is available again.")
        case unexpected:
            assert_never(unexpected)
    await _finish(record, content)
    if message is None:
        return
    try:
        await edit_channel_message(message, content=content, components=[])
    except ipy.errors.HTTPException:
        logging.exception("Unable to publish the outcome of clan chat reset %s", record.id)


async def _progress_message(bot: ipy.Client, record: ClanChatReset) -> ipy.Message | None:
    if record.message_id is None:
        return None
    try:
        channel = await bot.fetch_channel(record.channel_id)
        return None if channel is None else await channel.fetch_message(record.message_id)
    except ipy.errors.HTTPException:
        logging.exception("Unable to load the progress message of clan chat reset %s", record.id)
        return None


def _cancel_button(record: ClanChatReset) -> ipy.Button:
    return ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=CROSS_EMOJI,
                      custom_id=f"{CANCEL_PREFIX}|{record.id}")


def _relative(timestamp: float | None) -> str:
    return f"<t:{int(timestamp)}:R>" if timestamp else "never"


def _last_update(events: list[HelperJobEvent], label: str = "") -> str:
    return f" {label}{events[-1].message.rstrip('.')}." if events else ""


def _progress_text(record: ClanChatReset, status: str, events: list[HelperJobEvent]) -> str:
    return (f"{LOADING_EMOJI} Resetting **{record.clan_name}** chat. "
            f"Helper job `{record.job_id}` is {status}.{_last_update(events)}")


def _outcome_text(record: ClanChatReset, job: HelperJob) -> str:
    match job.status, job.result:
        case "succeeded", HelperResetClanChatResult(messages_sent=sent):
            return f"{SUCCESS_EMOJI} **{record.clan_name}** chat reset: Helper sent {sent} messages."
        case "failed", _:
            detail = (job.error or "Helper did not provide an error.").rstrip(".")
            return (f"{ERROR_EMOJI} Helper could not reset **{record.clan_name}** chat: {detail}."
                    f"{_last_update(job.events, 'Last update: ')}")
        case "cancelled", _:
            return f"{IMPORTANT_EMOJI} **{record.clan_name}** chat reset cancelled.{_last_update(job.events, 'Last update: ')}"
    raise AssertionError(f"Helper job {job.id} ended as {job.status} without a chat reset result.")


def _hold_line(record: ClanChatReset, availability: str | None) -> str:
    held = availability == record.hold
    if record.open:
        return "✅ Held for this reset" if held else f"⚠️ Not held by this reset. Availability: {availability}"
    if held:
        return "⚠️ Still held by this ended reset. An Elo Manager can free it from Clan Availability."
    return f"Availability: {availability}"


def _status_embed(record: ClanChatReset, live: HelperJob | HelperTrackingFailure | None, availability: str | None,
                  progress_link: str | None) -> ipy.Embed:
    overview = (f"Reset `{record.id}` · **{record.clan_name}**\n"
                f"{'Open' if record.open else 'Ended'} · requested by <@{record.requested_by}> "
                f"{_relative(record.created_at)}")
    if record.finished_at:
        overview += f" · ended {_relative(record.finished_at)}"
    if record.open:
        overview += "\n" + ("✅ Tracked" if _is_watched(record)
                            else "⚠️ Not tracked. A bot restart stops it and frees the clan.")
    if progress_link:
        overview += f"\n[Progress message]({progress_link})"
    saved = f"Job `{record.job_id or '-'}` · {record.job_status or '-'}"
    if record.last_event:
        saved += f"\nLast update: {record.last_event}"
    match live:
        case None:
            live_text = "No Helper job."
        case HelperTrackingFailure(reason=reason):
            live_text = f"⚠️ Helper unreachable: {reason}"
        case HelperJob(status=job_status, events=events, error=error):
            live_text = job_status + (f" · {events[-1].message}" if events else "") + (f"\n{error}" if error else "")
            if job_status != record.job_status:
                live_text = f"⚠️ Differs from the saved state.\n{live_text}"
        case unexpected:
            assert_never(unexpected)
    fields = [
        ipy.EmbedField(name="**Reset**", value=overview),
        ipy.EmbedField(name="**Clan**", value=_hold_line(record, availability)),
        ipy.EmbedField(name="**Helper (saved)**", value=saved),
        ipy.EmbedField(name="**Helper (live)**", value=live_text),
    ]
    if record.outcome:
        fields.append(ipy.EmbedField(name="**Outcome**", value=record.outcome))
    return ipy.Embed(title="**Chat Reset Status**", fields=fields,
                     footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()), color=embed_color())
