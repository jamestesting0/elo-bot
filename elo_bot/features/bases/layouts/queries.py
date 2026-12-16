from __future__ import annotations

from typing import TYPE_CHECKING, Final

import interactions as ipy
from beanie import PydanticObjectId
from beanie.odm.queries.find import FindMany
from pydantic import BaseModel, ConfigDict, Field

from elo_bot.core.base_elo import display_base_elo
from elo_bot.core.performance import performance_rank
from elo_bot.config.ids import LVL1_ROLES
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import BaseLayout, Match

if TYPE_CHECKING:
    from elo_bot.features.bases.layouts.ratings import RatingSnapshot

DEFAULT_BASE_LIST_SORT = "oldest"
ELO_SORTS = {"elo_hi": -1, "elo_lo": 1}
MIN_RANKED_BASE_DEFENSES: Final = 6
_ID_ORDERS = {"oldest": "+_id", "newest": "-_id"}


class BaseAutocompleteRow(BaseModel):
    model_config = ConfigDict(extra="ignore")
    district: str
    builder_id: str | None = None


class BaseExtractionAutocompleteRow(BaseAutocompleteRow):
    id: PydanticObjectId = Field(alias="_id")
    link: str


class BaseLeaderboardRow(BaseModel):
    model_config = ConfigDict(frozen=True)
    builder_id: str | None = None
    records: list

    class Settings:
        projection = {"_id": 0, "builder_id": 1, "records": 1}


class BaseListRow(BaseModel):
    """What a computed sort needs from one base, computed by MongoDB so the records stay in the database."""
    model_config = ConfigDict(frozen=True)
    id: PydanticObjectId = Field(alias="_id")
    entries: int
    seed: float | None = None
    stars: float | None = None
    destruction: float | None = None
    latest_attack: float | None = None

    class Settings:
        projection = {"_id": 1, "entries": 1, "seed": 1, "stars": 1, "destruction": 1, "latest_attack": 1}


def _record_values(position: int) -> dict:
    # A record is [attacker, stars, destruction] plus the attack time on newer records.
    return {"$map": {"input": "$records", "in": {"$arrayElemAt": ["$$this", position]}}}


_LIST_SORT_FIELDS = {
    "entries": {"$size": "$records"},
    "stars": {"$avg": _record_values(1)},
    "destruction": {"$avg": _record_values(2)},
}


def _resolve_builder_id(bot: ipy.Client, builder_id: str) -> str | None:
    return None if builder_id == str(bot.user.id) else builder_id


async def sort_bases(query: FindMany[BaseLayout]) -> list[BaseLeaderboardRow]:
    query = query.find({f"records.{MIN_RANKED_BASE_DEFENSES - 1}": {"$exists": True}})

    bases = await query.project(BaseLeaderboardRow).to_list()
    return sorted(bases, key=lambda base: base_performance(base.records))


def base_performance(records: list) -> tuple[float, float]:
    """The ranking of the attacks on a base; fewer stars, then less destruction, is better."""
    entries = len(records)
    return performance_rank(
        sum(record[1] for record in records) / entries, sum(record[2] for record in records) / entries,
    )


def _list_order(sort: str, row: BaseListRow, snapshot: RatingSnapshot | None = None) -> tuple:
    """Bases without the sorted value come last; equal bases keep the order they were added in."""
    if sort in ELO_SORTS:
        if not row.entries:
            elo = display_base_elo(row.seed) if row.seed is not None else None
        else:
            rating = snapshot.ratings.get(row.id) if snapshot else None
            elo = rating.elo if rating else None
        if elo is not None:
            return 0, ELO_SORTS[sort] * elo, row.id
        return 1, _list_order("best" if sort == "elo_hi" else "worst", row)
    if sort in ("best", "worst"):
        if not row.entries:
            return 1, 0.0, 0.0, row.id
        stars, destruction = performance_rank(row.stars, row.destruction)
        direction = -1 if sort == "worst" else 1
        return 0, direction * stars, direction * destruction, row.id
    if sort in ("most", "fewest"):
        return (-1 if sort == "most" else 1) * row.entries, row.id
    if sort == "recent":
        # Older records were saved without an attack time.
        if row.latest_attack is None:
            return 1 if row.entries else 2, 0.0, row.id
        return 0, -row.latest_attack, row.id
    raise ValueError(f"Unknown base list sort: {sort}")


async def _ranked_rows(query: FindMany[BaseLayout], sort: str, snapshot: RatingSnapshot | None) -> list[BaseListRow]:
    fields = dict(_LIST_SORT_FIELDS)
    if sort in ELO_SORTS:
        fields["seed"] = "$elo_seed.rating"
    elif sort == "recent":
        fields["latest_attack"] = {"$max": _record_values(3)}
    rows = await query.aggregate([{"$project": fields}], projection_model=BaseListRow).to_list()
    rows.sort(key=lambda row: _list_order(sort, row, snapshot))
    return rows


async def find_visible_base(query: FindMany[BaseLayout], base_id: str) -> BaseLayout | None:
    target = PydanticObjectId(base_id) if PydanticObjectId.is_valid(base_id) else base_id
    return await query.clone().find({"_id": target}).first_or_none()


async def locate_base(
        query: FindMany[BaseLayout], value: str, sort: str, *, snapshot: RatingSnapshot | None = None,
) -> tuple[BaseLayout | None, int, int]:
    selector = {"_id": PydanticObjectId(value)} if PydanticObjectId.is_valid(value) else {"link": value}
    base = await query.clone().find(selector).first_or_none()
    if base is None:
        return None, 0, 0
    if sort in _ID_ORDERS:
        before = "$lt" if sort == "oldest" else "$gt"
        index = await query.clone().find({"_id": {before: base.id}}).count()
        total = await query.count()
        return (base, index, total) if index < total else (None, 0, 0)
    rows = await _ranked_rows(query, sort, snapshot)
    for index, row in enumerate(rows):
        if row.id == base.id:
            return base, index, len(rows)
    return None, 0, 0


async def _one_listed_base(
        query: FindMany[BaseLayout], index: int, sort: str, *, total: int | None = None,
        snapshot: RatingSnapshot | None = None,
) -> tuple[BaseLayout | None, int]:
    if sort not in _ID_ORDERS:
        rows = await _ranked_rows(query, sort, snapshot)
        if not 0 <= index < len(rows):
            return None, len(rows)
        return await query.find(BaseLayout.id == rows[index].id).first_or_none(), len(rows)

    if total is None:
        total = await query.count()
    if index < 0 or index >= total:
        return None, total

    matches = await query.sort(_ID_ORDERS[sort]).skip(index).limit(1).to_list()
    return (matches[0] if matches else None), total


def _public_list_query(bot: ipy.Client, district: str, base_quality: str, builder_id: str):
    query = BaseLayout.find(BaseLayout.quality != "Private")
    if district != "Any":
        query = query.find(BaseLayout.district == district)
    if base_quality != "Any":
        query = query.find(BaseLayout.quality == base_quality)
    if builder_id != "Any":
        query = query.find(BaseLayout.builder_id == _resolve_builder_id(bot, builder_id))
    return query


async def visible_bases(
        bot: ipy.Client, viewer: ipy.Member, district: str = "Any", quality: str = "Any", builder: str = "Any",
) -> FindMany[BaseLayout]:
    user = str(viewer.id)
    if not viewer.has_any_role(LVL1_ROLES) and user != str(bot.owner.id):
        builder = user
    query = _public_list_query(bot, district, quality, builder)
    links = set()
    for match in await Match.find({"participants.user_id": user}).to_list():
        if not is_match_finished(match):
            links.update(base.link for side in match.participants for base in side.bases if base)
    if links:
        query = query.find({"link": {"$nin": list(links)}, "previous_links": {"$nin": list(links)}})
    return query
