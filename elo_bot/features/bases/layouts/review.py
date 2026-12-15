import re
from collections import defaultdict
from dataclasses import dataclass, replace
from functools import partial
from math import isfinite
from statistics import mean
from time import monotonic, time
from typing import Literal

import anyio
from beanie import PydanticObjectId
from pydantic import BaseModel, Field
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.core.base_review import (
    ApprovedMove, Defense, Pool, Proposal, Review, ReviewEntry, ReviewLayout, TIERS, guard_supply, review_tiers,
)
from elo_bot.core.match_results import is_match_finished
from elo_bot.core.performance import valid_defense
from elo_bot.db import BaseLayout, EloFinal, Match, Player, RecordedMatch, Season
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.db.player_models import BaseEloSeed, HelperBasePool, TierChange
from elo_bot.db.result_models import ResultBaseRollback
from elo_bot.features.bases.layouts.placement import placement_update
from elo_bot.features.bases.layouts.review_supply import protect_open_slots
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.matches.base_selection import district_base_quality
from elo_bot.features.seasons.selection import InvalidSeasonSelectionError, SeasonWindowRow, get_season_by_number


class CatalogRow(BaseModel):
    id: PydanticObjectId = Field(alias="_id")
    district: str
    quality: str
    tier_history: list[TierChange] = Field(default_factory=list)
    declined_target: str | None = None
    review_revision: int = 0
    elo_seed: BaseEloSeed | None = None
    link: str
    image_revision: int = 0
    previous_links: list[str] = Field(default_factory=list)
    builder_id: str | None = None
    normal_helper_handoffs: dict[str, float] = Field(default_factory=dict)
    records: list = Field(default_factory=list)


def restore_committed_defenses(catalog: list[CatalogRow], pending: dict[str, list[ResultBaseRollback]]) -> None:
    if not pending:
        return
    by_id = {base.id: base for base in catalog}
    for base in catalog:
        base.records = [r for r in base.records if not (
            isinstance(r, list) and len(r) >= 5 and str(r[4]).partition(":")[0] in pending)]
    for rollbacks in pending.values():
        for rollback in rollbacks:
            base = by_id.get(rollback.base_id)
            if base and rollback.record not in base.records:
                base.records.append(rollback.record)


@dataclass(frozen=True, slots=True)
class ReviewData:
    windows: list[SeasonWindowRow]
    catalog: list[CatalogRow]
    results: list[dict]
    reserved: dict[str, set[str]]
    matches: list[Match]
    players: dict[str, Player]
    final_id: str | None
    used_links: set[str]
    archive: int | None = None
    hidden: frozenset[str] = frozenset()


async def _snapshot(season: int | None) -> ReviewData:
    client = BaseLayout.get_pymongo_collection().database.client
    async with client.start_session(snapshot=True) as session:
        return await _read_review_data(session, season)


async def _identify_legacy_approvals(catalog: list[CatalogRow], session: AsyncClientSession) -> None:
    candidates = {}
    for base in catalog:
        if not base.tier_history:
            continue
        last = base.tier_history[-1]
        if not last.approved_by and sum((h.previous, h.quality) == (last.previous, last.quality)
                                        for h in base.tier_history) == 1:
            candidates[base.id] = last
    if not candidates:
        return
    async for doc in BaseLayout.get_pymongo_collection().find(
            {"_id": {"$in": list(candidates)}}, {"operation_receipts": 1}, session=session,
    ):
        change = candidates[doc["_id"]]
        pattern = re.compile(rf"tier:[a-f0-9]{{16}}:(\d+):{re.escape(change.previous)}:{re.escape(change.quality)}")
        actors = [m[1] for receipt in doc.get("operation_receipts", ()) if (m := pattern.fullmatch(receipt))]
        if len(actors) == 1:
            change.approved_by = actors[0]


async def _read_review_data(session: AsyncClientSession, season: int | None, viewer: str | None = None) -> ReviewData:
    windows = await Season.find_all(session=session).sort("season_number").project(SeasonWindowRow).to_list()
    now = time()
    number = windows[-1].season_number + 1 if windows else 1
    windows.append(SeasonWindowRow(season_number=number, start=windows[-1].end if windows else 0, end=int(now)))
    selected = get_season_by_number(windows, season) if season is not None else windows[-1]
    if selected is None or (season is not None and selected.start >= selected.end):
        raise InvalidSeasonSelectionError("Choose a season with a valid date range.")
    windows = [window for window in windows if window.season_number <= selected.season_number]
    catalog = await BaseLayout.find(
        {"quality": {"$in": list(TIERS)}, "expiration_date": {"$gt": now}}, session=session,
    ).sort("_id").project(CatalogRow).to_list()
    catalog = [b for b in catalog if b.id.generation_time.timestamp() < selected.end and
               b.quality in {district_base_quality(b.district, tier) for tier in TIERS}]
    if selected.season_number == number:
        await _identify_legacy_approvals(catalog, session)
    earliest = min((b.id.generation_time.timestamp() for b in catalog), default=selected.start)
    results = await RecordedMatch.get_pymongo_collection().find(
        {"time": {"$gte": min(earliest, selected.start) - 120, "$lt": selected.end}},
        {"time": 1, "players": 1, "operation_key": 1}, session=session,
    ).to_list()
    reserved = defaultdict(set)
    hidden = set()
    matches = await Match.find_all(session=session).to_list()
    pending = [op for match in matches if (op := match.result_operation) and not op.completed and not op.cancelled]
    if pending:
        restore_committed_defenses(catalog, {op.key: op.base_rollbacks for op in pending})
        keys = {op.key for op in pending}
        results = [r for r in results if (r.get("operation_key") or "").partition(":")[2] not in keys]
        saved = {r["_id"] for r in results}
        for operation in pending:
            previous = operation.previous_record
            if previous and previous.id not in saved and previous.time < selected.end:
                results.append(previous.model_dump())
    legacy_users = set()
    for match in matches:
        if is_match_finished(match):
            continue
        if (not match.final_id and any(match.final_districts)
                and not (match.primary_base_quality and match.secondary_base_quality)):
            legacy_users.update(p.user_id for p in match.participants)
        if viewer and any(p.user_id == viewer for p in match.participants):
            hidden.update(base.link for side in match.participants for base in side.bases if base)
        for side, participant in enumerate(match.participants):
            for base in participant.bases:
                if base:
                    reserved[base.link].add(match.participants[1 - side].user_id)
    async for result in FinalMatchResult.get_pymongo_collection().find(
        {"snapshot.outcome": "Played"}, {"snapshot.contestants": 1, "bases": 1}, session=session,
    ):
        for owner, links in result.get("bases", {}).items():
            for link in filter(None, links):
                reserved[link].update(user for user in result["snapshot"]["contestants"] if user != owner)
    players = {}
    if legacy_users:
        players = {p.user_id: p async for p in Player.find({"user_id": {"$in": list(legacy_users)}}, session=session)}
    final = None
    if any(m.final_id and not is_match_finished(m) for m in matches):
        final = await EloFinal.find_one({"active": True}, session=session)
    final_id = str(final.id) if final and final.state in {"BRACKET_READY", "RUNNING"} else None
    used_links = set(final.used_helper_base_links or ()) if final else set()
    if final_id and final.used_helper_base_links is None:
        used_links.update(b.link for m in matches if m.final_id == final_id
                          for side in m.participants for b in side.bases if b and b.base_quality)
    return ReviewData(windows, catalog, results, reserved, matches, players, final_id, used_links,
                      season if season != number else None, frozenset(hidden))


def _defenses(
        base: CatalogRow, windows: list[SeasonWindowRow], hits: dict[tuple[str, str, int, int], list[int]] | None,
        *, include_undated: bool = True, linked: dict[str, tuple] | None = None,
) -> tuple[Defense, ...]:
    first = {}
    latest = {}
    history = defaultdict(list)
    conflicts = set()
    born = base.id.generation_time.timestamp()
    for record in base.records:
        if not isinstance(record, (tuple, list)) or len(record) < 3:
            continue
        user, stars, destruction = record[:3]
        if type(user) not in (str, int) or not user or not valid_defense(stars, destruction):
            continue
        at = record[3] if len(record) >= 4 else None
        if at is None:
            if include_undated:
                history[str(user), 0].append(stars)
            continue
        if type(at) not in (int, float) or not isfinite(at) or not born <= at < windows[-1].end:
            continue
        periods = [w for w in windows if w.start <= at < w.end]
        if len(periods) != 1:
            history[str(user), 0].append(stars)
            continue
        period = periods[0]
        key = str(user), period.season_number
        history[key].append(stars)
        if hits is not None and len(record) >= 5:
            if not linked or linked.get(str(record[4])) != (base.id, str(user), base.district, stars, destruction, at):
                continue
        elif hits is not None:
            nearby = [t for t in hits.get((str(user), base.district, stars, destruction), ()) if abs(at - t) < 120]
            if len(nearby) != 1 or not period.start <= nearby[0] < period.end:
                continue
        latest[key] = max(at, latest.get(key, 0))
        if key not in first or at < first[key][0]:
            first[key] = (at, stars, destruction)
            conflicts.discard(key)
        elif at == first[key][0] and (stars, destruction) != first[key][1:]:
            conflicts.add(key)
    rows = []
    for key, scores in history.items():
        if key in conflicts:
            continue
        if key in first:
            rows.append(Defense(*key, first[key][1], latest[key], average=mean(scores)))
        else:
            rows.append(Defense(*key, mean(scores), verified=False))
    return tuple(rows)


def _review_inputs(data: ReviewData) -> tuple[list[ReviewLayout], dict[Pool, set[str]]]:
    selected = data.windows[-1]
    demand: dict[Pool, set[str]] = defaultdict(set)
    hits = defaultdict(list)
    linked = {}
    placements = {}
    for result in data.results:
        at = result["time"]
        for user, stats in result["players"].items():
            for name, score in (stats.get("districts") or {}).items():
                if key := score.get("defense_key"):
                    linked[key] = (score.get("layout_id"), user, name, score["stars"], score["destruction"],
                                   score.get("defended_at"))
                    placements[key] = (score.get("base_quality"), score.get("tier_revision", 0))
                else:
                    hits[user, name, score["stars"], score["destruction"]].append(at)
                tier = score.get("base_quality")
                if at < selected.end and tier in TIERS:
                    demand[name, tier].add(user)
    bases = []
    for base in data.catalog:
        excluded = set(base.normal_helper_handoffs)
        if base.builder_id:
            excluded.add(base.builder_id)
        for link in (base.link, *base.previous_links):
            excluded.update(data.reserved.get(link, ()))
        excluded.update(str(r[0]) for r in base.records if isinstance(r, (list, tuple)) and r)
        revision = len(base.tier_history)
        previous = ()
        current = base
        if revision:
            past, active = [], []
            for record in base.records:
                if not isinstance(record, (list, tuple)) or len(record) < 5:
                    past.append(record)
                    continue
                user, stars, destruction, at, key = record[:5]
                if (placements.get(str(key)) == (base.quality, revision)
                        and linked[str(key)] == (base.id, str(user), base.district, stars, destruction, at)):
                    active.append(record)
                else:
                    past.append(record)
            current = base.model_copy(update={"records": active})
            previous = _defenses(base.model_copy(update={"records": past}), data.windows, hits,
                                 include_undated=data.archive is None, linked=linked)
        rows = _defenses(current, data.windows, hits, include_undated=data.archive is None, linked=linked)
        entries = len(base.records) if data.archive is None else sum(
            1 for record in base.records if isinstance(record, (list, tuple)) and len(record) >= 4
            and type(record[3]) in (int, float) and record[3] < data.windows[-1].end
        )
        bases.append(ReviewLayout(str(base.id), base.district, base.quality, rows, frozenset(excluded),
                                  revision, previous, base.declined_target if data.archive is None else None,
                                  base.review_revision, entries=entries))
    return bases, demand


def _approved_moves(
        data: ReviewData, bases: list[ReviewLayout], demand: dict[Pool, set[str]],
        district: str | None, quality: str | None, direction: str | None, minimum_pools: dict[Pool, int] | None,
) -> tuple[ApprovedMove, ...]:
    if data.archive is not None:
        return ()
    moves = []
    for base, layout in zip(data.catalog, bases, strict=True):
        if not base.tier_history or (district and base.district != district):
            continue
        change = base.tier_history[-1]
        if (not change.approved_by or change.quality != base.quality or change.previous not in TIERS
                or (quality and change.previous != quality)):
            continue
        move_direction = "Promotions" if TIERS.index(change.quality) > TIERS.index(change.previous) else "Demotions"
        if not direction or direction == move_direction:
            moves.append(ApprovedMove(layout, change.previous, change.approved_by, change.at))
    moves.sort(key=lambda move: move.at, reverse=True)
    return tuple(guard_supply(bases, moves, demand, minimum_pools)) if moves else ()


def calculate_review(
        data: ReviewData, district: str | None = None, quality: str | None = None, direction: str | None = None,
        minimum_pools: dict[Pool, int] | None = None,
) -> Review:
    bases, demand = _review_inputs(data)
    report = review_tiers(bases, data.windows[-1].end, demand, district, quality, direction, season=data.archive,
                          minimum_pools=minimum_pools)
    approved = _approved_moves(data, bases, demand, district, quality, direction, minimum_pools)
    return protect_open_slots(replace(report, approved=approved), data)


async def load_review(
        season: int | None, district: str | None, quality: str | None, direction: str | None,
) -> Review:
    data = await _snapshot(season)
    return await anyio.to_thread.run_sync(calculate_review, data, district, quality, direction)


type ReviewAction = Literal["approve", "decline", "restore", "undo"]


async def apply_review_action(
        report: Review, proposal: ReviewEntry, action: ReviewAction, *, actor: str, token: str, link: str,
        image_revision: int, expires: float, district: str | None, quality: str | None, direction: str | None,
) -> Review | None:
    restoring = action == "restore"
    if report.season is not None or (proposal.blocked and not restoring):
        return None
    if isinstance(proposal, ApprovedMove) != (action == "undo"):
        return None
    if isinstance(proposal, Proposal) and proposal.declined != restoring:
        return None
    layout = proposal.layout
    minimums = {(p.layout.district, p.layout.quality): p.minimum_pool for p in report.proposals}

    async def apply(session: AsyncClientSession) -> ReviewData | None:
        data = await _read_review_data(session, None, actor)
        base = next((b for b in data.catalog if str(b.id) == layout.id), None)
        if (not base or base.quality != layout.quality or base.district != layout.district
                or len(base.tier_history) != layout.tier_revision
                or base.review_revision != layout.review_revision
                or base.link != link or base.image_revision != image_revision
                or not data.hidden.isdisjoint((base.link, *base.previous_links))):
            return None
        remaining = sum(b.district == layout.district and b.quality == layout.quality for b in data.catalog) - 1
        if not restoring and remaining < proposal.minimum_pool:
            return None

        bases, demand = await anyio.to_thread.run_sync(_review_inputs, data)
        if isinstance(proposal, ApprovedMove):
            approved = _approved_moves(data, bases, demand, district, quality, direction, minimums)
            fresh = protect_open_slots(Review(None, 0, 0, (), approved=approved), data)
            if not any(item.layout.id == layout.id and item.target == proposal.target and not item.blocked
                       and item.actor == proposal.actor and item.at == proposal.at for item in fresh.approved):
                return None
        else:
            fresh = await anyio.to_thread.run_sync(
                partial(review_tiers, bases, data.windows[-1].end, demand, approval_id=layout.id, minimum_pools=minimums),
            )
            current = next(iter(protect_open_slots(fresh, data).proposals), None)
            if (not current or (current.blocked and not restoring) or current.target != proposal.target
                    or current.category != proposal.category or current.historical != proposal.historical
                    or current.layout.defenses != layout.defenses):
                return None
            if action == "approve" and guard_supply(bases, [current], demand)[0].blocked:
                return None
        if monotonic() >= expires:
            return None

        if action in ("decline", "restore"):
            base.declined_target = None if restoring else proposal.target
            base.review_revision += 1
            saved = await BaseLayout.get_pymongo_collection().update_one(
                {"_id": base.id, "expiration_date": {"$gt": time()}},
                {"$set": {"declined_target": base.declined_target, "review_revision": base.review_revision,
                          "declined_by": None if restoring else actor, "declined_at": None if restoring else time()}},
                session=session,
            )
            return data if saved.modified_count else None

        prefix = "tier" if action == "approve" else "tier-undo"
        receipt = f"{prefix}:{token}:{actor}:{layout.quality}:{proposal.target}"
        query, update = placement_update(
            {"_id": base.id, "district": layout.district, "link": link,
             "expiration_date": {"$gt": time()}, "operation_receipts": {"$ne": receipt}},
            {"quality": proposal.target}, layout.quality, layout.tier_revision,
        )
        change = update["$push"]["tier_history"]
        if action == "approve":
            change["approved_by"] = actor
        update["$addToSet"] = {"operation_receipts": receipt}
        saved = await BaseLayout.get_pymongo_collection().update_one(query, update, session=session)
        if not saved.modified_count:
            return None
        for tier in sorted((layout.quality, proposal.target)):
            await HelperBasePool.get_pymongo_collection().update_one(
                {"_id": f"{layout.district}:{tier}"}, {"$inc": {"review_revision": 1}},
                upsert=True, session=session,
            )
        base.quality = proposal.target
        base.tier_history.append(TierChange.model_validate(change))
        base.declined_target = None
        return data

    result = await transaction(apply)
    if result is None:
        return None
    return await anyio.to_thread.run_sync(calculate_review, result, district, quality, direction, minimums)
