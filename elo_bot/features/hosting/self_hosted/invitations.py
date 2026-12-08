import asyncio
import logging
from collections.abc import Sequence
from hashlib import sha256
from typing import assert_never
from weakref import WeakValueDictionary

import anyio
import interactions as ipy
from beanie import Link
from interactions.api.http.route import Route
from pymongo.errors import PyMongoError

from elo_bot.config.ids import AUTOMATIC_MATCH_THREAD, BOT_ID, ELO_BLACKLIST_ROLE, LVL2_ROLES, MAIN_GUILD
from elo_bot.core.match_results import is_valid_complete_match_result
from elo_bot.db import Match, Player, RecordedMatch
from elo_bot.db.final_models import FinalPlayerProfile


INVITATION_LOCKS: WeakValueDictionary[str, anyio.Lock] = WeakValueDictionary()
PAIRING_GRANTS: dict[str, asyncio.Task[None]] = {}


async def is_automatic_thread_member(bot: ipy.Client, user_id: str) -> bool | None:
    """Return membership, or None when Discord's HTTP retries ended without a response."""
    try:
        membership = await bot.http.request(Route(
            "GET", "/channels/{thread_id}/thread-members/{user_id}",
            thread_id=AUTOMATIC_MATCH_THREAD, user_id=user_id,
        ))
    except ipy.errors.NotFound as error:
        if error.code == 10003:
            raise
        return False
    if membership is None:
        logging.warning("Discord did not confirm automatic match thread membership for player %s", user_id)
        return None
    return True


async def grant_at_pairing(bot: ipy.Client, user_id: str) -> None:
    lock = INVITATION_LOCKS.setdefault(user_id, anyio.Lock())
    async with lock:
        if await is_automatic_thread_member(bot, user_id) is not False:
            return
        try:
            member = await bot.fetch_member(user_id, MAIN_GUILD, force=True)
        except ipy.errors.NotFound:
            return
        if member is None or member.has_role(ELO_BLACKLIST_ROLE) or any(member.has_role(role) for role in LVL2_ROLES):
            return
        player = await Player.find_one({"user_id": user_id}, fetch_links=True)
        if player and await has_two_completed_matches(player):
            await bot.http.add_thread_member(AUTOMATIC_MATCH_THREAD, int(user_id))


def schedule_pairing_grants(bot: ipy.Client, match: Match) -> None:
    if bot.user is None or bot.user.id != BOT_ID:
        return
    for participant in match.participants:
        user_id = participant.user_id
        if user_id in PAIRING_GRANTS:
            continue
        task = asyncio.create_task(grant_at_pairing(bot, user_id), name=f"self-host:{match.id}:{user_id}")
        PAIRING_GRANTS[user_id] = task
        task.add_done_callback(_pairing_grant_finished)


def _pairing_grant_finished(task: asyncio.Task[None]) -> None:
    _, _, user_id = task.get_name().split(":")
    PAIRING_GRANTS.pop(user_id)
    if not task.cancelled() and (error := task.exception()) is not None:
        logging.error("Self-host grant %s failed", task.get_name(), exc_info=error)


async def has_two_completed_matches(player: Player) -> bool:
    """Count historical records and complete stored sides once per match."""
    recorded_match_ids = set()
    recorded_identities = set()
    for record in player.matches:
        match record:
            case RecordedMatch(operation_key=str() as key) if not key.startswith("manual:") and ":" in key:
                match_id = key.split(":", 1)[0]
                recorded_match_ids.add(match_id)
                recorded_identities.add(f"match:{match_id}")
            case RecordedMatch():
                recorded_identities.add(f"record:{record.id}")
            case Link():
                continue
            case unreachable:
                assert_never(unreachable)
    count = len(recorded_identities)
    if count >= 2:
        return True
    profile = await FinalPlayerProfile.find_one({"user_id": player.user_id})
    if profile is not None:
        count += sum(stats.played for stats in profile.editions.values())
    if count >= 2:
        return True
    matches = await Match.find({"participants.user_id": player.user_id, "final_superseded": {"$ne": True}}).to_list()
    counted_ids = recorded_match_ids
    for match in matches:
        match_id = str(match.id)
        if match.result_operation and match.result_operation.cancelled:
            continue
        if match_id in counted_ids or match.recorded_match_id:
            continue
        if match.final_result_id:
            continue
        for participant in match.participants:
            if participant.user_id != player.user_id:
                continue
            results = participant.result
            if (len(results) in {3, 7} and all(isinstance(result, str) and result for result in results)
                    and is_valid_complete_match_result("\n".join(results), len(results))):
                count += 1
                counted_ids.add(match_id)
                break
        if count >= 2:
            return True
    return count >= 2


async def invite_eligible_players(bot: ipy.Client, user_ids: Sequence[str], *, pending_only: bool = False) -> None:
    """Check newly stored completions and recover interrupted invitations without another ping."""
    for user_id in dict.fromkeys(user_ids):
        lock = INVITATION_LOCKS.setdefault(user_id, anyio.Lock())
        async with lock:
            try:
                query = {"user_id": user_id}
                player = await Player.find_one(query)
                if (player is None or player.self_host_invitation_message_id is not None
                        or (pending_only and not player.self_host_invitation_attempted)):
                    continue
                player = await Player.find_one(query, fetch_links=True)
                if (player is None or player.self_host_invitation_message_id is not None
                        or (pending_only and not player.self_host_invitation_attempted)):
                    continue
                if not await has_two_completed_matches(player):
                    continue
                if await is_automatic_thread_member(bot, user_id) is not False:
                    continue

                thread = await bot.fetch_channel(AUTOMATIC_MATCH_THREAD)
                member = await bot.fetch_member(user_id, thread.guild.id, force=True)
                if member is None or any(member.has_role(role) for role in LVL2_ROLES):
                    continue
                nonce = sha256(f"self-host-invitation:{player.id}".encode()).hexdigest()[:24]
                message = None
                if player.self_host_invitation_attempted:
                    async for previous in thread.history(limit=0):
                        if str(previous.nonce) == nonce and previous.author.id == bot.user.id:
                            message = previous
                            break
                collection = Player.get_pymongo_collection()
                if message is None:
                    claim = await collection.update_one(
                        {"_id": player.id, "self_host_invitation_message_id": None},
                        {"$set": {"self_host_invitation_attempted": True}},
                    )
                    if claim.matched_count != 1:
                        continue
                    message = await thread.send(
                        f"<@{user_id}> You can now self-host your matches! "
                        "Use `/self host war` or `/self host live` in your match thread.",
                        allowed_mentions=ipy.AllowedMentions(users=[user_id]),
                        nonce=nonce,
                        enforce_nonce=True,
                    )
                    if message is None:
                        logging.warning("Discord did not confirm the self-host invitation for player %s", user_id)
                        continue
                await collection.update_one(
                    {"_id": player.id, "self_host_invitation_message_id": None},
                    {"$set": {"self_host_invitation_message_id": int(message.id)}},
                )
            except (ipy.errors.HTTPException, PyMongoError):
                logging.exception("Self-host invitation for player %s remains pending", user_id)
