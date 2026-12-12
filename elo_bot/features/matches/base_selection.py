import random
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.db import BaseLayout, Match
from elo_bot.config.game import BASE_TIERS
from typing import Optional
from elo_bot.db import Player
from elo_bot.core.finals import FinalError, is_final_match
from elo_bot.features.bases.layouts.queries import MIN_RANKED_BASE_DEFENSES, base_performance
from elo_bot.features.matches.controls import update_match


def district_base_quality(district: str | None, quality: str) -> str:
    if district == "Wizard Valley":
        return {"Average": "Good", "Good": "Great", "Great": "Excellent", "Excellent": "Excellent"}.get(
            quality, quality,
        )
    if district == "Capital Peak":
        return {"Average": "Average", "Good": "Good", "Great": "Good", "Excellent": "Excellent"}.get(
            quality, quality,
        )
    return quality


def final_top_half[T](layouts: list[T]) -> list[T]:
    ranked = sorted((base for base in layouts if len(base.records) >= MIN_RANKED_BASE_DEFENSES),
                    key=lambda base: (base_performance(base.records), base.link))
    return ranked[:(len(ranked) + 1) // 2]


def eligible_final_bases[T](top_half: list[T], player_id: str, excluded: set[str]) -> list[T]:
    return [base for base in top_half if base.builder_id != player_id and base.link not in excluded]


async def pick_secondary_index(match: Match, side: int, primary: str, secondary: str,
                               *, session: AsyncClientSession | None = None) -> int:
    participant = match.participants[side]
    candidates = list(range(len(match.final_districts)))
    # Older partial selections have no saved assignment. Preserve their generated base qualities.
    links = [base.link for base in participant.bases if base and base.expiration_date is None and not base.base_quality]
    layouts = await BaseLayout.find({"link": {"$in": links}}, session=session).to_list() if links else []
    qualities = {layout.link: layout.quality for layout in layouts}
    for index, base in enumerate(participant.bases):
        if base is None or base.expiration_date is not None:
            continue
        assigned_quality = base.base_quality or qualities.get(base.link)
        district = match.final_districts[index]
        primary_quality = district_base_quality(district, primary)
        secondary_quality = district_base_quality(district, secondary)
        if assigned_quality not in (primary_quality, secondary_quality):
            continue
        candidates = [seed for seed in candidates if assigned_quality == (
            secondary_quality if seed == index else primary_quality
        )]
    if not candidates:
        raise ValueError("The existing generated bases do not match this match's primary and secondary quality mix.")

    return candidates[random.randint(0, len(candidates) - 1)]


async def ensure_secondary_base_index(match: Match, side: int, primary: str, secondary: str) -> Match:
    participant = match.participants[side]
    if participant.secondary_base_index is not None or all(participant.bases):
        return match

    seed = await pick_secondary_index(match, side, primary, secondary)
    field = f"participants.{side}.secondary_base_index"
    identity = {"_id": match.id, f"participants.{side}.user_id": participant.user_id}
    if is_final_match(match):
        if not await update_match(match, {**identity, field: None}, {"$set": {field: seed}}):
            raise FinalError("The match changed before its bases could be selected.")
    else:
        await match.get_pymongo_collection().update_one(
            {**identity, field: None}, {"$set": {field: seed}},
        )
    # Reload the winning assignment, including when another selector claimed it first.
    fresh = await Match.find_one(identity)
    if fresh is None or fresh.participants[side].secondary_base_index is None:
        raise RuntimeError("The match changed before its base quality assignment could be saved.")
    return fresh


def get_base_quality(player_doc: Player, opponent_doc: Player, match_doc: Optional[Match] = None):
    if match_doc and is_final_match(match_doc):
        return "Excellent", "Excellent"
    if match_doc and match_doc.primary_base_quality and match_doc.secondary_base_quality:
        return match_doc.primary_base_quality, match_doc.secondary_base_quality

    player_quality = "Excellent"
    opponent_quality = "Excellent"
    for quality, (lower, upper) in BASE_TIERS.items():
        if lower <= player_doc.elo <= upper:
            player_quality = quality

        if lower <= opponent_doc.elo <= upper:
            opponent_quality = quality

    if player_doc.elo >= opponent_doc.elo:
        primary_quality = player_quality
        secondary_quality = opponent_quality
    else:
        primary_quality = opponent_quality
        secondary_quality = player_quality

    return primary_quality, secondary_quality
