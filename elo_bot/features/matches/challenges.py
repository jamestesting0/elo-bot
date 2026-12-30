import asyncio
from collections.abc import Sequence
from datetime import datetime, timedelta

from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.core.finals import FinalError
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import Match, Player
from elo_bot.db.player_models import MatchPlayerStats, RecordedMatch
from elo_bot.db.token_models import TokenItemUse
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.tokens.items import finish_use
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK

# Serializes acceptance against closing an invitation and against its district choices.
CHALLENGE_ACCEPT_LOCK = asyncio.Lock()

CODE_UNAVAILABLE = "The override code has expired or was already used."


def weekly_challenge_balance(player_matches: Sequence[RecordedMatch], now: float) -> int:
    """Replay the trailing seven days without carrying challenge debt forward."""
    week_start = now - timedelta(days=7).total_seconds()
    recent_matches = [match for match in player_matches if week_start <= match.time <= now]
    balance = 0
    for match in sorted(recent_matches, key=lambda match: (match.time, int(match.id))):
        if match.is_challenge:
            balance = max(0, balance - 1)
        elif getattr(match, "bcc_forfeit", False) is not True:
            balance += 1
    return balance


async def available_challenges(player: Player, now: float) -> int:
    """Deduct accepted challenges whose results are not yet in the player's history."""
    balance = weekly_challenge_balance(player.matches, now)
    slots = await QUEUE_OPERATION_LOCK.slots(str(player.user_id))
    if slots.get("challenge", {}).get("accepted"):
        balance = max(0, balance - 1)
    recorded_ids = {match.id for match in player.matches}
    accepted_matches = await Match.find({
        "is_challenge": True,
        "participants.user_id": player.user_id,
        "participants": {"$not": {"$elemMatch": {"confirmed": {"$ne": True}}}},
    }).to_list()
    for match in accepted_matches:
        record_id = match.recorded_match_id
        if match.result_operation and match.result_operation.record:
            record_id = match.result_operation.record.id
        if record_id not in recorded_ids:
            balance = max(0, balance - 1)
    return balance


def get_last_challenge(player_matches: list[RecordedMatch], player_id: str) -> MatchPlayerStats | None:
    # sort matches by ID to ensure the correct order
    sorted_matches = sorted(player_matches, key=lambda m: int(m.id))

    count = 0
    for match in reversed(sorted_matches):
        if count >= 5:
            return None

        if match.is_challenge:
            return match.players[player_id]

        count += 1

    return None


async def in_other_challenge(player_id: str, match_id: object) -> bool:
    """Whether the player has another unfinished challenge that is accepted or that they sent.

    Received invitations are ignored, so a player holding several from before invitations were limited to
    one per player can still accept one of them.
    """
    others = await Match.find({"is_challenge": True, "participants.user_id": player_id,
                               "_id": {"$ne": match_id}}).to_list()
    for other in others:
        index = next(i for i, participant in enumerate(other.participants) if participant.user_id == player_id)
        accepted = all(participant.confirmed for participant in other.participants)
        if (accepted or index == 0) and not is_match_finished(other, player=index if other.is_war else None):
            return True
    return False


def challenge_week(now: datetime) -> str:
    return f"{now.year}.{now.strftime('%U')}"


def has_challenge_slot(last_challenged: Sequence[str], week: str) -> bool:
    """The sender may have two accepted challenges per week."""
    return not (len(last_challenged) >= 2 and all(record == week for record in last_challenged))


def charge_challenge_slot(last_challenged: Sequence[str], week: str) -> list[str]:
    slots = list(last_challenged) + [""] * (2 - len(last_challenged))
    for index, record in enumerate(slots):
        if record != week:
            slots[index] = week
            break
    return slots


async def accept_challenge(match: Match, now: datetime) -> None:
    """Confirm the recipient, charge the sender's weekly slot and consume a reserved code in one transaction.

    The match starts here, so both players' Elo is stored with the confirmation.
    """
    week = challenge_week(now)
    recipient_id = match.participants[1].user_id
    sender_id = match.participants[0].user_id

    async def accept(session: AsyncClientSession) -> None:
        use = None
        if match.token_challenge_use is not None:
            use = await TokenItemUse.get(match.token_challenge_use, session=session)
            if use is None or use.state != "reserved" or use.target != match.token:
                raise FinalError(CODE_UNAVAILABLE)
        players = Player.get_pymongo_collection()
        ratings = {"elo": 1, "highest_elo": 1}
        sender = await players.find_one({"user_id": sender_id}, {**ratings, "last_challenged": 1}, session=session)
        recipient = await players.find_one({"user_id": recipient_id}, ratings, session=session)

        query = {"_id": match.id, "participants.1.user_id": recipient_id, "participants.1.confirmed": False}
        if use is not None:
            query["token_challenge_use"] = use.id
        confirmation = {"participants.1.confirmed": True,
                        "participants.0.matched_elo": sender["elo"] if sender else None,
                        "participants.1.matched_elo": recipient["elo"] if recipient else None,
                        "participants.0.highest_elo_at_match": sender.get("highest_elo") if sender else None,
                        "participants.1.highest_elo_at_match": recipient.get("highest_elo") if recipient else None}
        if match.confirmation_tracking:
            confirmation |= {"participants.1.confirmed_at": now.timestamp(),
                             "participants.1.confirmation_method": "manual"}
        result = await Match.get_pymongo_collection().update_one(query, {"$set": confirmation}, session=session)
        if not result.matched_count:
            raise FinalError("This challenge is no longer awaiting acceptance.")

        if sender is None:
            raise FinalError("The challenger is no longer registered.")
        slots = sender.get("last_challenged") or []
        if not has_challenge_slot(slots, week):
            raise FinalError("The challenger has already used both challenges this week.")
        await players.update_one({"_id": sender["_id"]},
                                 {"$set": {"last_challenged": charge_challenge_slot(slots, week)}}, session=session)

        if use is not None and not await finish_use(use, session, consume=True):
            raise FinalError(CODE_UNAVAILABLE)

    await transaction(accept)
