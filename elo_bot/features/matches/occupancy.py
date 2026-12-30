from dataclasses import dataclass

import interactions as ipy

from elo_bot.db import Match
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK
from elo_bot.core.match_results import is_match_finished


@dataclass(frozen=True, slots=True)
class PlayerOccupied:
    message: str
    component: ipy.Button | None = None


async def is_player_occupied(player_id: str, *, challenge: bool = False) -> PlayerOccupied | None:
    """Ranked matches and challenges are counted apart: each kind only blocks another of the same kind.

    Elo Final matches block neither. A pending challenge counts for both its sender and its recipient.
    """
    slots = await QUEUE_OPERATION_LOCK.slots(str(player_id))
    if slots.get("challenge" if challenge else "ranked"):
        return PlayerOccupied("Finish your Better Clan Capital match or search first.")
    matches = await Match.find({
        "participants.user_id": str(player_id),
        "format": {"$ne": "elo_final_seven"},
        # Rows written before `is_challenge` existed are ranked matches.
        "is_challenge": True if challenge else {"$ne": True},
    }).to_list()

    for match in matches:
        if match.is_autowin:
            continue

        participant = next((p for p in match.participants if p.user_id == str(player_id)))
        opponent = next(p for p in match.participants if p.user_id != str(player_id))
        if challenge and not match.thread:
            if all(p.confirmed for p in match.participants):
                return PlayerOccupied(
                    f"Your challenge against <@{opponent.user_id}> is accepted. Its match thread is being opened.")
            if match.participants[0].user_id == str(player_id):
                return PlayerOccupied(f"You have an unconfirmed challenge request against <@{opponent.user_id}>.")
            return PlayerOccupied(f"<@{opponent.user_id}> has challenged to you, please accept or reject it.")

        # unconfirmed normal match (district selection stage)
        if not match.thread:
            if participant.confirmed:
                return PlayerOccupied(f"You have an upcoming match against <@{opponent.user_id}>.")
            else:
                return PlayerOccupied(
                    "You have an unconfirmed match, please check your DM or confirm it now.",
                    ipy.Button(
                        style=ipy.ButtonStyle.GRAY,
                        label="Confirm Match",
                        custom_id=f"confirm_occupied_match|{match.token}"
                    ),
                )

        # regular matches finish together; war matches finish per player
        finished_player = match.participants.index(participant) if match.is_war else None
        if not is_match_finished(match, player=finished_player):
            kind = "challenge" if challenge else "match"
            return PlayerOccupied(f"You have an unfinished {kind} in <#{match.thread}>.")

    return None


async def unfinished_opponents(player_id: str) -> set[str]:
    """Players this player has an unfinished ranked match or challenge with; Elo Final matches are excluded."""
    matches = await Match.find(
        {"participants.user_id": str(player_id), "format": {"$ne": "elo_final_seven"}}
    ).to_list()
    slots = await QUEUE_OPERATION_LOCK.slots(str(player_id))
    return {entry["other"] for entry in slots.values() if entry.get("other")} | {participant.user_id for match in matches if not is_match_finished(match)
            for participant in match.participants if participant.user_id != str(player_id)}
