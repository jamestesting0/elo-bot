import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from statistics import mean
from time import time

import anyio
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from elo_bot.core.base_elo import REFERENCE_RATINGS, base_elo
from elo_bot.core.base_review import Review, TIERS, unseeded_base_elo
from elo_bot.db import BaseLayout, Match, Season
from elo_bot.db.player_models import BaseEloSeed
from elo_bot.db.result_models import ResultBaseRollback
from elo_bot.features.bases.layouts.queries import MIN_RANKED_BASE_DEFENSES
from elo_bot.features.bases.layouts.review import CatalogRow, _defenses, restore_committed_defenses
from elo_bot.features.seasons.selection import SeasonWindowRow


@dataclass(frozen=True, slots=True)
class BaseRating:
    id: PydanticObjectId
    district: str
    quality: str
    builder_id: str | None
    elo: int
    attackers: int

    @property
    def provisional(self) -> bool:
        return self.attackers < MIN_RANKED_BASE_DEFENSES


@dataclass(frozen=True, slots=True)
class RatingSnapshot:
    ratings: dict[PydanticObjectId, BaseRating]
    built_at: int
    stale: bool = False
    tier_means: dict[str, float] = field(default_factory=dict)

    def leaderboard(self, district: str, quality: str) -> list[BaseRating]:
        eligible = [r for r in self.ratings.values()
                    if not r.provisional and r.district == district and r.quality == quality]
        return sorted(eligible, key=lambda r: (-r.elo, -r.attackers, r.id))


def _calculate(catalog: list[CatalogRow], seasons: list[SeasonWindowRow],
               through_season: int | None = None) -> RatingSnapshot:
    now = int(time())
    if through_season is None:
        windows = [*seasons, SeasonWindowRow(season_number=seasons[-1].season_number + 1 if seasons else 1,
                                            start=seasons[-1].end if seasons else 0, end=now + 1)]
    else:
        windows = [window for window in seasons if window.season_number <= through_season]
        if not windows or windows[-1].season_number != through_season:
            return RatingSnapshot({}, now)
        catalog = [base for base in catalog if base.id.generation_time.timestamp() < windows[-1].end]
    defenses = [_defenses(base, windows, None, include_undated=through_season is None) for base in catalog]
    scores = unseeded_base_elo([base.district for base in catalog], defenses)
    ratings = {}
    peers = defaultdict(list)
    for base, score, rows in zip(catalog, scores, defenses, strict=True):
        elo = base_elo(score, len(rows), base.elo_seed.rating if base.elo_seed else None)
        if elo is None:
            continue
        rating = BaseRating(base.id, base.district, base.quality, base.builder_id, elo,
                            len({row.attacker for row in rows}))
        ratings[base.id] = rating
        if not rating.provisional and score is not None:
            peers[base.quality].append(score)
    return RatingSnapshot(ratings, now, tier_means={tier: mean(values) for tier, values in peers.items()})


async def _inputs() -> tuple[list[CatalogRow], list[SeasonWindowRow]]:
    client = BaseLayout.get_pymongo_collection().database.client
    async with client.start_session(snapshot=True) as session:
        catalog = await BaseLayout.find({"quality": {"$in": list(TIERS)}}, session=session).sort(
            "_id").project(CatalogRow).to_list()
        seasons = await Season.find_all(session=session).sort("season_number").project(SeasonWindowRow).to_list()
        pending = await Match.get_pymongo_collection().find(
            {"result_operation.completed": False, "result_operation.cancelled": {"$ne": True}},
            {"result_operation.key": 1, "result_operation.base_rollbacks": 1}, session=session,
        ).to_list()
    restore_committed_defenses(catalog, {
        op["key"]: [ResultBaseRollback.model_validate(r) for r in op.get("base_rollbacks", ())]
        for op in (item["result_operation"] for item in pending)
    })
    return catalog, seasons


async def _rating_changes(token: dict | None) -> tuple[dict | None, bool]:
    db = BaseLayout.get_pymongo_collection().database
    names = [model.get_collection_name() for model in (BaseLayout, Season, Match)]
    pipeline = [{"$match": {"ns.coll": {"$in": names}}}]
    try:
        if token is not None:
            async with await db.watch(pipeline, resume_after=token, max_await_time_ms=1) as stream:
                if await stream.try_next() is None and stream.alive and stream.resume_token is not None:
                    return stream.resume_token, False
        # Start before reading the snapshot so writes during the read cannot be missed.
        async with await db.watch(pipeline) as stream:
            return stream.resume_token, True
    except PyMongoError:
        logging.warning("Cannot check Base Elo changes; reading the catalog.", exc_info=True)
        return None, True


class BaseRatings:
    def __init__(self) -> None:
        self._lock = anyio.Lock()
        self._inputs: tuple[list[CatalogRow], list[SeasonWindowRow]] | None = None
        self._snapshot: RatingSnapshot | None = None
        self._view_token: dict | None = None

    async def seed(self, quality: str) -> BaseEloSeed:
        snapshot = await self.load()
        return BaseEloSeed(quality=quality, rating=snapshot.tier_means.get(quality, REFERENCE_RATINGS[quality]), version=2)

    async def review_scores(self, report: Review) -> dict[str, int]:
        if not report.entries:
            return {}
        try:
            if report.season is None:
                snapshot = await self.load()
            else:
                catalog, seasons = await _inputs()
                snapshot = await anyio.to_thread.run_sync(_calculate, catalog, seasons, report.season)
        except PyMongoError:
            logging.warning("Base Elo unavailable for tier review", exc_info=True)
            return {}
        if snapshot.stale:
            return {}
        return {row.layout.id: rating.elo for row in report.entries
                if (rating := snapshot.ratings.get(PydanticObjectId(row.layout.id))) is not None}

    async def load(self, *, for_view: bool = False) -> RatingSnapshot:
        last = self._snapshot
        async with self._lock:
            if self._snapshot is not None and last is not self._snapshot:
                return self._snapshot
            token = None
            if for_view:
                token, changed = await _rating_changes(self._view_token)
                if not changed and self._snapshot is not None:
                    self._view_token = token
                    return self._snapshot
            self._view_token = None
            try:
                inputs = await _inputs()
            except PyMongoError:
                if self._snapshot is None:
                    raise
                logging.warning("Base Elo refresh failed. Serving the previous snapshot.", exc_info=True)
                return replace(self._snapshot, stale=True)
            if self._snapshot is None or self._inputs != inputs:
                self._snapshot = await anyio.to_thread.run_sync(_calculate, *inputs)
                self._inputs = inputs
            self._view_token = token
            return self._snapshot
