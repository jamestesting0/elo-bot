import random
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from beanie import PydanticObjectId
from pydantic import BaseModel, Field
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.errors import DuplicateKeyError

from elo_bot.core.finals import FinalError, is_final_match
from elo_bot.db import BaseLayout, BaseLink, Match
from elo_bot.db.match_models import HelperBaseAssignment
from elo_bot.db.player_models import HelperBasePool
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.matches.base_history import attack_time, final_base_history, helper_assignment
from elo_bot.features.matches.base_selection import district_base_quality

FRESH_DEFENSE_TARGET = 10
UNSEEN = -1


class _Layout(BaseModel):
    id: PydanticObjectId = Field(alias="_id")
    link: str
    image_url: str
    quality: str
    records: list = Field(default_factory=list)
    builder_id: str | None = None
    previous_links: list[str] = Field(default_factory=list)
    normal_helper_onboarding: bool = False
    last_normal_helper_assignment: float | None = None
    normal_helper_handoffs: dict[str, float] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Candidate:
    layout: _Layout
    last_seen: float
    last_used: float
    created: float


@dataclass(frozen=True, slots=True)
class _Slot:
    defender: int
    index: int
    pool: str
    candidates: list[_Candidate]


@dataclass(frozen=True, slots=True)
class _Pick:
    slot: _Slot
    candidate: _Candidate
    used_fresh_turn: bool = False


@dataclass(frozen=True, slots=True)
class _History:
    user_id: str
    occupied_ids: set[PydanticObjectId]
    occupied_links: set[str]
    final_hits: dict[str, float]


class _NewPoolRace(RuntimeError):
    pass


async def _history(user_id: str, session: AsyncClientSession) -> _History:
    occupied_ids: set[PydanticObjectId] = set()
    occupied_links: set[str] = set()
    for match in await Match.find({"participants.user_id": user_id}, session=session).to_list():
        defender = next((i for i, p in enumerate(match.participants) if p.user_id != user_id), None)
        if defender is not None:
            for index, base in enumerate(match.participants[defender].bases):
                if base:
                    occupied_links.add(base.link)
                    if assignment := helper_assignment(match, defender, index):
                        occupied_ids.add(assignment.layout_id)
    final_hits, _ = await final_base_history(user_id, session=session)
    return _History(user_id, occupied_ids, occupied_links, final_hits)


def _candidates(layouts: list[_Layout], match: Match, defender: int, history: _History) -> list[_Candidate]:
    attacker = 1 - defender
    opposite_bases = match.participants[attacker].bases
    excluded_links = history.occupied_links | {base.link for base in opposite_bases if base}
    excluded_ids = history.occupied_ids | {
        assignment.layout_id for index in range(len(opposite_bases))
        if (assignment := helper_assignment(match, attacker, index)) is not None
    }
    candidates = []
    for layout in layouts:
        links = (layout.link, *layout.previous_links)
        if (layout.builder_id == history.user_id or layout.id in excluded_ids
                or not excluded_links.isdisjoint(links)):
            continue
        last_seen = max(layout.normal_helper_handoffs.get(history.user_id, UNSEEN),
                        *(history.final_hits.get(link, UNSEEN) for link in links))
        last_defense = 0.0
        for record in layout.records:
            if isinstance(record, (list, tuple)) and record:
                timestamp = attack_time(record)
                last_defense = max(last_defense, timestamp)
                if str(record[0]) == history.user_id:
                    last_seen = max(last_seen, timestamp)
        candidates.append(_Candidate(layout, last_seen, layout.last_normal_helper_assignment or last_defense,
                                     layout.id.generation_time.timestamp()))
    return candidates


def _pick(slot: _Slot, turn: int, excluded: PydanticObjectId | None = None) -> _Pick:
    candidates = [candidate for candidate in slot.candidates if candidate.layout.id != excluded]
    least_seen = min(candidate.last_seen for candidate in candidates)
    candidates = [candidate for candidate in candidates if candidate.last_seen == least_seen]
    if least_seen != UNSEEN:
        finalists = sorted(candidates, key=lambda candidate: (len(candidate.layout.records), random.random()))[:3]
        return _Pick(slot, random.choices(finalists, weights=[2, 1, 1][:len(finalists)], k=1)[0])
    if turn % 4 != 3:
        fresh = [candidate for candidate in candidates if candidate.layout.normal_helper_onboarding
                 and len(candidate.layout.records) < FRESH_DEFENSE_TARGET]
        if fresh:
            best = min(fresh, key=lambda candidate: (
                bool(candidate.layout.records), -len(candidate.layout.records), candidate.last_used or candidate.created,
                candidate.layout.id,
            ))
            return _Pick(slot, best, used_fresh_turn=True)
    best = min(candidates, key=lambda candidate: (candidate.last_used or candidate.created, candidate.layout.id))
    return _Pick(slot, best)


def _pick_district(slots: list[_Slot], turns: dict[str, int]) -> list[_Pick]:
    if not slots or any(not slot.candidates for slot in slots):
        return []
    if len(slots) == 1:
        return [_pick(slots[0], turns[slots[0].pool])]

    orders = []
    constrained, other = sorted(slots, key=lambda slot: len(slot.candidates))
    for first, second in ((constrained, other), (other, constrained)):
        sole_second = second.candidates[0].layout.id if len(second.candidates) == 1 else None
        if all(candidate.layout.id == sole_second for candidate in first.candidates):
            continue
        first_pick = _pick(first, turns[first.pool], sole_second)
        second_pick = _pick(second, turns[second.pool] + (first.pool == second.pool),
                            first_pick.candidate.layout.id)
        orders.append([first_pick, second_pick])
    return min(orders, key=lambda picks: (
        sum(pick.candidate.last_seen != UNSEEN for pick in picks),
        sum(pick.candidate.last_seen for pick in picks),
        -sum(pick.used_fresh_turn for pick in picks),
    ), default=[])


async def _draw(
        current: Match, defenders: tuple[int, ...], session: AsyncClientSession, qualities: tuple[str, str],
) -> Match:
    now = datetime.now().timestamp()
    histories: dict[int, _History] = {}
    pools: dict[str, list[_Layout]] = {}
    turns: dict[str, int] = {}
    picks: list[_Pick] = []
    for index, district in enumerate(current.final_districts):
        slots = []
        for defender in defenders:
            participant = current.participants[defender]
            attacker = 1 - defender
            if participant.bases[index]:
                continue
            if attacker not in histories:
                histories[attacker] = await _history(current.participants[attacker].user_id, session)
            nominal = qualities[1] if index == participant.secondary_base_index else qualities[0]
            quality = district_base_quality(district, nominal)
            pool = f"{district}:{quality}"
            if pool not in pools:
                state = await HelperBasePool.get(pool, session=session)
                turns[pool] = state.picks if state else 0
                pools[pool] = await BaseLayout.find({
                    "district": district, "quality": quality, "expiration_date": {"$gt": now},
                }, session=session).project(_Layout).to_list()
            slots.append(_Slot(defender, index, pool, _candidates(pools[pool], current, defender, histories[attacker])))
        chosen = _pick_district(slots, turns)
        for pick in chosen:
            turns[pick.slot.pool] += 1
        picks.extend(chosen)
    if picks:
        await _commit(current, picks, now, session)
    return current


async def _commit(match: Match, picks: list[_Pick], now: float, session: AsyncClientSession) -> None:
    assignments = {}
    empty_slots = {}
    for pick in picks:
        layout = pick.candidate.layout
        side, slot = pick.slot.defender, pick.slot.index
        base = BaseLink(link=layout.link, image=layout.image_url, base_quality=layout.quality)
        assignment = HelperBaseAssignment(layout_id=layout.id, link=layout.link, assigned_at=now)
        key = f"{side}:{slot}"
        slot_path = f"participants.{side}.bases.{slot}"
        assignments[slot_path] = base.model_dump()
        assignments[f"normal_helper_assignments.{key}"] = assignment.model_dump()
        empty_slots[slot_path] = None
        match.participants[side].bases[slot] = base
        match.normal_helper_assignments[key] = assignment

    saved = await Match.get_pymongo_collection().update_one(
        {"_id": match.id, **empty_slots}, {"$set": assignments}, session=session,
    )
    if not saved.matched_count:
        raise FinalError("The match changed before its bases could be saved. Try again.")
    ids = list({pick.candidate.layout.id for pick in picks})
    updated = await BaseLayout.get_pymongo_collection().update_many(
        {"_id": {"$in": ids}}, {"$max": {"last_normal_helper_assignment": now}}, session=session,
    )
    if updated.matched_count != len(ids):
        raise FinalError("A Helper base changed before it could be saved. Try again.")
    for pool, count in sorted(Counter(pick.slot.pool for pick in picks).items()):
        try:
            await HelperBasePool.get_pymongo_collection().update_one(
                {"_id": pool}, {"$inc": {"picks": count}}, upsert=True, session=session,
            )
        except DuplicateKeyError as error:
            if error.has_error_label("TransientTransactionError"):
                raise
            raise _NewPoolRace from error


async def rotate_helper_bases(match: Match, defenders: tuple[int, ...], qualities: tuple[str, str]) -> Match:
    if all(all(match.participants[defender].bases) for defender in defenders):
        return match
    participants = [p.user_id for p in match.participants]

    async def draw(session: AsyncClientSession) -> Match:
        current = await Match.get(match.id, session=session)
        if (current is None or is_final_match(current) or [p.user_id for p in current.participants] != participants
                or current.final_districts != match.final_districts):
            raise FinalError("The match changed before its bases could be selected. Try again.")
        if current.result_operation or current.recorded_match_id or current.is_autowin:
            return current
        return await _draw(current, defenders, session, qualities)

    try:
        selected = await transaction(draw)
    except _NewPoolRace:
        selected = await transaction(draw)
    selected._save_state()
    return selected
