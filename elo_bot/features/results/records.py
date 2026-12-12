from beanie.odm.operators.find.comparison import In
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.core.performance import valid_defense
from elo_bot.db import BaseLayout, Player, RecordedMatch
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.features.leaderboards.stats import (
    get_avg_destruction, get_avg_stars, get_opponent_avg_destruction, get_opponent_avg_stars, get_wins,
)


async def add_recorded_match(player: Player, recorded_match: RecordedMatch) -> int:
    player_id = player.user_id
    reference = recorded_match.to_ref()
    stats = recorded_match.players[player_id]
    while True:
        new_elo = player.elo + stats.elo_change
        result = await Player.get_pymongo_collection().update_one(
            {"user_id": player_id, "elo": player.elo, "matches": {"$ne": reference}},
            {
                "$inc": {"elo": stats.elo_change, "wins": int(stats.won)},
                "$addToSet": {"matches": reference},
                "$max": {"highest_elo": new_elo},
            },
        )
        if result.matched_count:
            return new_elo
        player = await Player.find_one(Player.user_id == player_id)
        if not player:
            raise LookupError(player_id)
        if any(match.to_ref() == reference for match in player.matches):
            return player.elo


def player_statistics(matches, user_id: str) -> dict[str, int | float]:
    """The player statistics derived from their match history."""
    return {
        "wins": get_wins(matches, user_id),
        "avg_stars": get_avg_stars(matches, user_id),
        "avg_destruction": get_avg_destruction(matches, user_id),
        "opponent_avg_stars": get_opponent_avg_stars(matches, user_id),
        "opponent_avg_destruction": get_opponent_avg_destruction(matches, user_id),
    }


STATISTIC_FIELDS = ("wins", "avg_stars", "avg_destruction", "opponent_avg_stars", "opponent_avg_destruction")


async def refresh_player_stats(user_id: str) -> Player:
    """Recompute the player's statistics from their match history; the history keeps the matches loaded."""
    while True:
        player = await Player.find_one(Player.user_id == user_id)
        if not player:
            raise LookupError(user_id)
        expected_history = [record.to_ref() for record in player.matches]
        player_matches = await RecordedMatch.find(In("_id", [ref.id for ref in expected_history])).to_list()
        stats_update = player_statistics(player_matches, user_id)
        # The statistics read with the player come before the history: a match edit saved since changes them, so
        # the write retries instead of storing statistics from the history before the edit. None matches a field
        # an older player document does not have yet.
        result = await Player.get_pymongo_collection().update_one(
            {"user_id": user_id, "matches": expected_history,
             **{field: {"$in": [getattr(player, field), None]} for field in STATISTIC_FIELDS}},
            {"$set": stats_update},
        )
        if result.matched_count:
            return player.model_copy(update={**stats_update, "matches": player_matches})


async def sync_linked_defenses(
        original: RecordedMatch | ResultRecordSnapshot, edited: ResultRecordSnapshot | None,
        session: AsyncClientSession,
) -> None:
    for user, player in original.players.items():
        for district, old in player.districts.items():
            if not old.layout_id or not old.defense_key or old.defended_at is None:
                continue
            new = edited.players[user].districts[district] if edited else None
            if new and (new.stars, new.destruction) == (old.stars, old.destruction):
                continue
            collection = BaseLayout.get_pymongo_collection()
            doc = await collection.find_one({"_id": old.layout_id}, {"records": 1}, session=session)
            if not doc:
                continue
            records = doc.get("records", [])
            index = next((i for i, row in enumerate(records)
                          if isinstance(row, list) and len(row) >= 5 and row[4] == old.defense_key), len(records))
            if new and valid_defense(new.stars, new.destruction):
                records[index:index + 1] = [[user, new.stars, new.destruction, old.defended_at, old.defense_key]]
            elif index < len(records):
                records.pop(index)
            else:
                continue
            await collection.update_one({"_id": old.layout_id}, {"$set": {"records": records}}, session=session)


async def remove_base_record(
        base: BaseLayout,
        record: list[str | int | float],
        *,
        receipt: str | None = None,
) -> None:
    while base:
        if receipt and receipt in base.operation_receipts:
            return
        index = next((i for i in range(len(base.records) - 1, -1, -1) if base.records[i] == record), None)
        if index is None and not receipt:
            return
        query = {"_id": base.id, "records": base.records}
        updates = {}
        if index is not None:
            updates["$set"] = {"records": base.records[:index] + base.records[index + 1:]}
        if receipt:
            query["operation_receipts"] = {"$ne": receipt}
            updates["$addToSet"] = {"operation_receipts": receipt}
        result = await BaseLayout.get_pymongo_collection().update_one(
            query, updates,
        )
        if result.matched_count:
            return
        base = await BaseLayout.find_one(BaseLayout.id == base.id)
