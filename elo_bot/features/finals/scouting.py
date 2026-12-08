import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from hashlib import sha256
from typing import Final

from aiohttp import ClientError
from beanie import PydanticObjectId
import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.core.finals import FINAL_SCOUT_WINDOW, FinalError, is_final_match
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import EloFinal, Match
from elo_bot.db.match_models import FinalScoutReminder
from elo_bot.discord.channels import ChannelLookupUnverified, fetch_existing_channel
from elo_bot.features.finals.matches import require_current_match
from elo_bot.features.finals.posts import PostReference
from elo_bot.features.finals.scout_images import request_scout_views
from elo_bot.features.matches.attack_bases import choose_bases
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.matches.timing import awaiting_scheduled_start

_PREPARING = asyncio.Lock()
FINAL_BASES_LOCKED = "Your bases are locked because scouting has opened for this match."
_REMINDER_GRACE: Final = 120
_REMINDER_TEXT: Final = "Your match starts in 30 minutes. You can use {command} to scout your opponent's bases."


def scheduled_scout_opens_at(match: Match, attacker: int) -> int | None:
    scheduled = match.scheduled_times[attacker]
    return None if scheduled is None else scheduled - FINAL_SCOUT_WINDOW


def scout_opens_at(match: Match, attacker: int) -> int | None:
    if attacker in match.final_scouting_paused_sides:
        return None
    return scheduled_scout_opens_at(match, attacker)


def _due_reminders(match: Match) -> dict[str, int]:
    """Map each distinct due time's nonce to one eligible side."""
    now = time.time()
    due = {}
    for side in range(2 if match.is_war else 1):
        opens = scout_opens_at(match, side)
        if (opens is None or not opens <= now < opens + _REMINDER_GRACE
                or not awaiting_scheduled_start(match, side)
                or is_match_finished(match, side if match.is_war else None)):
            continue
        nonce = sha256(
            f"final-scout:{match.id}:{match.final_contestant_revision}:{match.final_attempt}:{opens}".encode()
        ).hexdigest()[:24]
        receipt = match.final_scout_reminders.get(nonce)
        if receipt is None or receipt.message_id is None:
            due.setdefault(nonce, side)
    return due


async def _current_reminder_match(match: Match) -> Match | None:
    current = await Match.get(match.id)
    if (current is None or current.thread != match.thread or not current.final_id
            or current.final_result_operation is not None):
        return None
    final = await EloFinal.get(PydanticObjectId(current.final_id))
    if final is None or not final.active or final.state in {"CANCELLING", "CANCELLED", "COMPLETED"}:
        return None
    try:
        node = require_current_match(final, current)
    except FinalError:
        return None  # A newer pairing owns the node.
    if node.result_id or node.thread_id != current.thread or node.scheduled_times != current.scheduled_times:
        return None
    return current


async def _recover_reminder(thread: ipy.ThreadChannel, reference: PostReference,
                            receipt: FinalScoutReminder) -> ipy.Message | None:
    # Discord can return empty history on permission denial, rather than raising.
    required = ipy.Permissions.VIEW_CHANNEL | ipy.Permissions.READ_MESSAGE_HISTORY
    try:
        allowed = thread.permissions_for(reference.author_id)
    except (ValueError, RuntimeError) as error:
        raise ChannelLookupUnverified(f"Could not verify history permission for thread {thread.id}") from error
    if allowed & required != required:
        raise ChannelLookupUnverified(f"Could not verify history permission for thread {thread.id}")
    after = ipy.Snowflake.from_datetime(datetime.fromtimestamp(receipt.claimed_at - 0.001, timezone.utc))
    candidate = None
    async for message in thread.history(limit=0, after=after):
        if message.author.id != reference.author_id:
            continue
        if str(message.nonce) == reference.nonce:
            return message
        if reference.match_history and reference.match_history(message):
            candidate = message
    return candidate


async def _deliver_reminder(thread: ipy.ThreadChannel, bot: ipy.Client, match: Match, nonce: str) -> None:
    players = [int(player.user_id) for player in match.participants]
    content = "\n".join([*(f"<@{player}>" for player in players),
                         _REMINDER_TEXT.format(command=bot.mention_command("match base scout"))])
    collection = Match.get_pymongo_collection()
    path = f"final_scout_reminders.{nonce}"
    receipt = match.final_scout_reminders.get(nonce)
    if isinstance(receipt, FinalScoutReminder):
        claimed_at = receipt.claimed_at
        known_ids = {item.message_id for item in match.final_scout_reminders.values()}
        normalized_content = re.sub(r"</match base scout:\d+>", "</match base scout>", content)
        # A previous war reminder can have identical copy. Do not recover it for a second slot.
        def matches_history(message: ipy.Message) -> bool:
            return (message.nonce is None and int(message.id) not in known_ids
                    and re.sub(r"</match base scout:\d+>", "</match base scout>", message.content) == normalized_content
                    and message.created_at.timestamp() >= claimed_at)

        reference = PostReference(nonce, bot.user.id, match_history=matches_history)
        message = await _recover_reminder(thread, reference, receipt)
        if message is not None:
            await collection.update_one({"_id": match.id, f"{path}.message_id": None},
                                        {"$set": {f"{path}.message_id": int(message.id)}})
            return
        current = await _current_reminder_match(match)
        if current is None or current.final_scout_reminders.get(nonce) != receipt:
            return
        match = current
        expected = {f"{path}.attempts": receipt.attempts, f"{path}.message_id": None}
        update = {"$inc": {f"{path}.attempts": 1}}
    else:
        expected = {path: {"$exists": False}}
        claimed_at = int(time.time() * 1000) / 1000
        update = {"$set": {path: FinalScoutReminder(claimed_at=claimed_at).model_dump()}}

    side = _due_reminders(match).get(nonce)
    if side is None:
        return
    claimed = await collection.update_one({
        "_id": match.id, "thread": match.thread, "is_war": match.is_war,
        "final_id": match.final_id, "final_node_id": match.final_node_id,
        "final_contestant_revision": match.final_contestant_revision, "final_attempt": match.final_attempt,
        "final_superseded": False, "final_result_id": None, "final_result_operation": None,
        f"scheduled_times.{side}": match.scheduled_times[side], f"times.{side}": match.times[side],
        f"final_hosting_times.{side}": None, "final_scouting_paused_sides": {"$ne": side},
        **expected,
    }, update)
    if not claimed.matched_count:
        return
    latest = await _current_reminder_match(match)
    if latest is None or nonce not in _due_reminders(latest):
        return
    claimed_receipt = latest.final_scout_reminders.get(nonce)
    if (not isinstance(claimed_receipt, FinalScoutReminder) or claimed_receipt.claimed_at != claimed_at
            or claimed_receipt.attempts != (receipt.attempts + 1 if isinstance(receipt, FinalScoutReminder) else 1)):
        return
    message = await thread.send(content, allowed_mentions=ipy.AllowedMentions(users=players),
                                nonce=nonce, enforce_nonce=True)
    await collection.update_one({"_id": match.id, f"{path}.message_id": None},
                                {"$set": {f"{path}.message_id": int(message.id)}})


async def _remind_at_opening(bot: ipy.Client, match: Match) -> None:
    if not match.thread or not is_final_match(match) or not _due_reminders(match):
        return
    thread = await fetch_existing_channel(bot, int(match.thread))
    if not isinstance(thread, ipy.ThreadChannel) or thread.locked or str(thread.id) != match.thread:
        return
    async with match_message_lock(match.thread):
        # Re-read after Discord lookup; a different pairing or schedule may now own this thread.
        for nonce in _due_reminders(match):
            current = await _current_reminder_match(match)
            if current is not None and nonce in _due_reminders(current):
                await _deliver_reminder(thread, bot, current, nonce)


async def _prepare_side(bot: ipy.Client, match: Match, attacker: int) -> None:
    defender = 1 - attacker
    opens = scout_opens_at(match, attacker)
    if (opens is not None and time.time() >= opens and match.final_started_times[attacker] is None
            and not all(match.participants[defender].bases)):
        users = [await bot.fetch_user(int(participant.user_id)) for participant in match.participants]
        match = await choose_bases(match.token, users[attacker], users[defender], return_match_data=True)
    if any(base and not base.scout_view for base in match.participants[defender].bases):
        request_scout_views(bot, match.id, defender)


async def prepare_open_scouting(bot: ipy.Client) -> None:
    """Send due notices, retry captures and fill missing bases when scouting opens."""
    if _PREPARING.locked():
        return
    async with _PREPARING:
        finals = [str(final.id) for final in await EloFinal.find({"active": True}).to_list()]
        matches = await Match.find({"final_id": {"$in": finals}, "final_superseded": False,
                                    "final_result_id": None, "final_result_operation": None,
                                    "thread": {"$ne": None}}).to_list()
        for match in matches:
            try:
                await _remind_at_opening(bot, match)
            except (PyMongoError, ipy.errors.HTTPException, ChannelLookupUnverified, ClientError, OSError):
                logging.getLogger(__name__).exception("Could not deliver the scouting reminder for Final match %s",
                                                      match.id)
        for match in matches:
            for attacker in (0, 1):
                try:
                    await _prepare_side(bot, match, attacker)
                except (FinalError, ipy.errors.HTTPException):
                    logging.exception("Scouting for Final match %s could not be prepared", match.token)
