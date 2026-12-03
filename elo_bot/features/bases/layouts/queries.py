import interactions as ipy
from beanie import PydanticObjectId
from beanie.odm.queries.find import FindMany
from pydantic import BaseModel, ConfigDict, Field

from elo_bot.core.performance import performance_rank
from elo_bot.db import BaseLayout

DEFAULT_BASE_LIST_SORT = "oldest"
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
    model_config = ConfigDict(frozen=True)
    id: PydanticObjectId = Field(alias="_id")
    records: list

    class Settings:
        projection = {"_id": 1, "records": 1}


def _resolve_builder_id(bot: ipy.Client, builder_id: str) -> str | None:
    return None if builder_id == str(bot.user.id) else builder_id


async def sort_bases(query: FindMany[BaseLayout]) -> list[BaseLeaderboardRow]:
    query = query.find({"records.5": {"$exists": True}})

    bases = await query.project(BaseLeaderboardRow).to_list()
    return sorted(bases, key=lambda base: base_performance(base.records))


def base_performance(records: list) -> tuple[float, float] | None:
    """The ranking of the attacks on a base; fewer stars, then less destruction, is better."""
    if not records:
        return None
    entries = len(records)
    return performance_rank(
        sum(record[1] for record in records) / entries, sum(record[2] for record in records) / entries,
    )


def _list_order(sort: str, row: BaseListRow) -> tuple:
    """Bases without the sorted value come last; equal bases keep the order they were added in."""
    if sort in ("best", "worst"):
        performance = base_performance(row.records)
        if performance is None:
            return 1, 0.0, 0.0, row.id
        direction = -1 if sort == "worst" else 1
        return 0, direction * performance[0], direction * performance[1], row.id
    if sort in ("most", "fewest"):
        return (-1 if sort == "most" else 1) * len(row.records), row.id
    if sort == "recent":
        # Older records were saved without an attack time.
        latest = max((record[3] for record in row.records if len(record) > 3), default=None)
        if latest is None:
            return 1 if row.records else 2, 0.0, row.id
        return 0, -latest, row.id
    raise ValueError(f"Unknown base list sort: {sort}")


async def _one_listed_base(
        query: FindMany[BaseLayout], index: int, sort: str, *, total: int | None = None,
) -> tuple[BaseLayout | None, int]:
    if sort not in _ID_ORDERS:
        rows = sorted(await query.project(BaseListRow).to_list(), key=lambda row: _list_order(sort, row))
        if not 0 <= index < len(rows):
            return None, len(rows)
        return await BaseLayout.get(rows[index].id), len(rows)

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
