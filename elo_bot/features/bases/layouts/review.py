from collections import defaultdict
from dataclasses import dataclass, replace
from functools import partial
from math import isfinite
from statistics import mean
from time import monotonic, time

import anyio
from beanie import PydanticObjectId
from pydantic import BaseModel, Field
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.core.base_review import Defense, Pool, Proposal, Review, ReviewLayout, TIERS, guard_supply, review_tiers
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
        bases.append(ReviewLayout(str(base.id), base.district, base.quality, rows, frozenset(excluded),
                                  revision, previous))
    return bases, demand


def calculate_review(
        data: ReviewData, district: str | None = None, quality: str | None = None, direction: str | None = None,
) -> Review:
    bases, demand = _review_inputs(data)
    report = review_tiers(bases, data.windows[-1].end, demand, district, quality, direction, season=data.archive)
    return protect_open_slots(report, data)


async def load_review(
        season: int | None, district: str | None, quality: str | None, direction: str | None,
) -> Review:
    data = await _snapshot(season)
    return await anyio.to_thread.run_sync(calculate_review, data, district, quality, direction)


def _remaining_review(
        report: Review, proposal: Proposal, bases: list[ReviewLayout], demand: dict[Pool, set[str]],
) -> Review:
    catalog = {b.id: b for b in bases}
    moved = proposal.layout.id
    catalog[moved] = replace(catalog[moved], quality=proposal.target)
    remaining = [row for row in report.proposals if row.layout.id != moved and row.layout.id in catalog
                 and catalog[row.layout.id].quality == row.layout.quality
                 and catalog[row.layout.id].tier_revision == row.layout.tier_revision
                 and catalog[row.layout.id].district == row.layout.district]
    return replace(report, proposals=tuple(guard_supply(list(catalog.values()), remaining, demand)))


async def approve_move(
        report: Review, proposal: Proposal, *, actor: str, token: str, link: str, image_revision: int, expires: float,
) -> Review | None:
    if report.season is not None or proposal.blocked:
        return None
    layout = proposal.layout
    receipt = f"tier:{token}:{actor}:{layout.quality}:{proposal.target}"

    async def apply(session: AsyncClientSession) -> Review | None:
        data = await _read_review_data(session, None, actor)
        base = next((b for b in data.catalog if str(b.id) == layout.id), None)
        if (not base or base.quality != layout.quality or base.district != layout.district
                or len(base.tier_history) != layout.tier_revision
                or base.link != link or base.image_revision != image_revision
                or not data.hidden.isdisjoint((base.link, *base.previous_links))):
            return None
        remaining = sum(b.district == layout.district and b.quality == layout.quality for b in data.catalog) - 1
        if remaining < proposal.minimum_pool:
            return None

        bases, demand = await anyio.to_thread.run_sync(_review_inputs, data)
        fresh = await anyio.to_thread.run_sync(
            partial(review_tiers, bases, data.windows[-1].end, demand, approval_id=layout.id),
        )
        current = next(iter(protect_open_slots(fresh, data).proposals), None)
        if (not current or current.blocked or current.target != proposal.target
                or current.category != proposal.category or current.historical != proposal.historical
                or current.layout.defenses != layout.defenses or monotonic() >= expires):
            return None

        query, update = placement_update(
            {"_id": base.id, "district": layout.district, "link": link,
             "expiration_date": {"$gt": time()}, "operation_receipts": {"$ne": receipt}},
            {"quality": proposal.target}, layout.quality, layout.tier_revision,
        )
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
        return protect_open_slots(_remaining_review(report, proposal, bases, demand), data)

    return await transaction(apply)
