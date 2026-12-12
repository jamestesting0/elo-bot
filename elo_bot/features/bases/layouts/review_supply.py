from collections import defaultdict
from dataclasses import replace
from functools import cache
from typing import TYPE_CHECKING

from elo_bot.core.base_review import Pool, Review, ReviewEntry
from elo_bot.core.finals import is_final_match
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import Match
from elo_bot.features.matches.base_selection import (
    district_base_quality, eligible_final_bases, final_top_half, get_base_quality,
)
from elo_bot.features.matches.helper_base_rotation import eligible_normal_bases, occupied_bases

if TYPE_CHECKING:
    from elo_bot.features.bases.layouts.review import CatalogRow, ReviewData


def _fillable_slots(choices: list[set[str]]) -> int:
    """Maximum number of slots that can receive distinct links, regardless of draw order."""
    assigned: dict[str, int] = {}

    def assign(slot: int, seen: set[str]) -> bool:
        for link in choices[slot]:
            if link in seen:
                continue
            seen.add(link)
            if link not in assigned or assign(assigned[link], seen):
                assigned[link] = slot
                return True
        return False

    return sum(assign(slot, set()) for slot in range(len(choices)))


def _loses_final_supply(
        excellent: list["CatalogRow"], base: "CatalogRow", slots: list[tuple[str, set[str]]],
) -> bool:
    def options(pool: list["CatalogRow"]) -> list[set[str]]:
        ranked = final_top_half(pool)
        return [{b.link for b in eligible_final_bases(ranked, user, excluded)} for user, excluded in slots]

    before = options(excellent)
    if base.quality == "Excellent":
        after = options([b for b in excellent if b.id != base.id])
    else:
        after = options([*excellent, base])
    return (any(old and not new for old, new in zip(before, after, strict=True))
            or _fillable_slots(after) < _fillable_slots(before))


def _normal_slots(data: "ReviewData", match: Match):
    primary, secondary = match.primary_base_quality, match.secondary_base_quality
    if not primary or not secondary:
        first, second = (data.players.get(p.user_id) for p in match.participants)
        if not first or not second:
            return
        primary, secondary = get_base_quality(first, second)
    for side, defender in enumerate(match.participants):
        seed = defender.secondary_base_index
        for index, district in enumerate(match.final_districts):
            if not district or defender.bases[index]:
                continue
            possible = (primary, secondary) if seed is None else (secondary if index == seed else primary,)
            for quality in {district_base_quality(district, t) for t in possible}:
                yield (district, quality), side


def protect_open_slots(report: Review, data: "ReviewData") -> Review:
    if not report.entries or not data.matches or report.season is not None:
        return report
    pools: dict[Pool, list[CatalogRow]] = defaultdict(list)
    for base in data.catalog:
        pools[base.district, base.quality].append(base)
    pending = {(row.layout.district, row.layout.quality) for row in report.entries if not row.blocked}
    protected: set[str] = set()
    final_slots: dict[str, list[tuple[str, set[str]]]] = defaultdict(list)
    by_user = defaultdict(list)
    for match in data.matches:
        for participant in match.participants:
            by_user[participant.user_id].append(match)

    @cache
    def occupied(user: str):
        return occupied_bases(user, by_user[user])

    for match in data.matches:
        if len(match.participants) != 2 or is_match_finished(match):
            continue
        if is_final_match(match):
            if match.final_id != data.final_id:
                continue
            for side, defender in enumerate(match.participants):
                attacker = match.participants[1 - side]
                excluded = data.used_links.union(occupied(attacker.user_id)[1], (b.link for b in attacker.bases if b))
                for district, base in zip(match.final_districts, defender.bases, strict=True):
                    if not base:
                        final_slots[district].append((attacker.user_id, excluded))
            continue

        choices = defaultdict(list)
        for pool, side in _normal_slots(data, match):
            if pool in pending:
                attacker = match.participants[1 - side].user_id
                available = eligible_normal_bases(pools[pool], match, side, *occupied(attacker))
                choices[pool].append({base.link for base in available})
        for slots in choices.values():
            for links in slots:
                if len(links) == 1:
                    protected.update(links)
            if len(slots) == 2 and all(slots) and len(slots[0] | slots[1]) == 2:
                protected.update(*slots)

    def check[T: ReviewEntry](row: T) -> T:
        if row.blocked:
            return row
        district, source = row.layout.district, row.layout.quality
        base = next(b for b in pools[district, source] if str(b.id) == row.layout.id)
        if base.link in protected:
            return replace(row, blocked="An ongoing match needs this base to fill an open slot.")
        if (district in final_slots and "Excellent" in (source, row.target)
                and _loses_final_supply(pools[district, "Excellent"], base, final_slots[district])):
            return replace(row, blocked="This move would leave the ongoing Final short of eligible bases.")
        return row

    return replace(report, proposals=tuple(check(row) for row in report.proposals),
                   approved=tuple(check(row) for row in report.approved))
