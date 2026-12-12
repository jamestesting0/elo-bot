"""`/data edit match`: unsaved edits live in a `MatchEditDraft`; saving rewrites the recorded match."""

from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta

import anyio
from beanie import PydanticObjectId
from bson import DBRef
from pymongo import ReturnDocument

from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import Match, Player, RecordedMatch
from elo_bot.db.match_edit_models import MatchEditDraft
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.db.token_models import ParticipantStake, TokenAward
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.hosting.war.result_store import RESULT_FINALIZATION_LOCKS
from elo_bot.features.players.data_boundary import PLAYER_DATA_BOUNDARY
from elo_bot.features.results.records import player_statistics, sync_linked_defenses

EDITOR_LIFETIME = timedelta(minutes=15)
EXPIRED = "This editor expired. Run `/data edit match` again."
CHANGED = "The match changed since this editor opened. Run `/data edit match` again."


class MatchEditError(RuntimeError):
    pass


def _expiry() -> datetime:
    return datetime.now(UTC) + EDITOR_LIFETIME


def _record_snapshot(raw: dict) -> ResultRecordSnapshot:
    return ResultRecordSnapshot.model_validate({**raw, "id": raw["_id"]})


# Edits. Each returns a new snapshot; totals and the winner always follow the district scores.

def with_score(record: ResultRecordSnapshot, side: int, index: int, score: str) -> ResultRecordSnapshot:
    record = record.model_copy(deep=True)
    attacker = record.players[list(record.players)[side]]
    district = attacker.districts[list(attacker.districts)[index]]
    district.stars, district.destruction = get_stars(score), get_destruction(score)
    first, second = record.players.values()
    for stats in (first, second):
        stats.stars = sum(entry.stars for entry in stats.districts.values())
        stats.destruction = sum(entry.destruction for entry in stats.districts.values())
    for stats, opponent in ((first, second), (second, first)):
        stats.opponent_stars, stats.opponent_destruction = opponent.stars, opponent.destruction
        stats.won = (stats.stars, stats.destruction) > (opponent.stars, opponent.destruction)
    return record


def with_elo_change(record: ResultRecordSnapshot, side: int, elo_change: int) -> ResultRecordSnapshot:
    record = record.model_copy(deep=True)
    record.players[list(record.players)[side]].elo_change = elo_change
    return record


def with_time(record: ResultRecordSnapshot, time: int) -> ResultRecordSnapshot:
    return record.model_copy(update={"time": time}, deep=True)


def with_type(record: ResultRecordSnapshot, is_challenge: bool) -> ResultRecordSnapshot:
    return record.model_copy(update={"is_challenge": is_challenge}, deep=True)


# Drafts.

async def open_match_edit(record: RecordedMatch, owner_id: str, names: dict[str, str]) -> MatchEditDraft:
    original = ResultRecordSnapshot.model_validate(record.model_dump())
    rows = await Player.get_pymongo_collection().find(
        {"user_id": {"$in": list(original.players)}}, {"user_id": 1, "elo": 1},
    ).to_list()
    return await MatchEditDraft(
        owner_id=owner_id, original=original, edited=original.model_copy(deep=True), names=names,
        elos={row["user_id"]: row["elo"] for row in rows}, expires_at=_expiry(),
    ).insert()


async def load_match_edit(draft_id: str, owner_id: str) -> MatchEditDraft:
    draft = await MatchEditDraft.find_one(
        {"_id": PydanticObjectId(draft_id), "expires_at": {"$gt": datetime.now(UTC)}},
    )
    if draft is None:
        raise MatchEditError(EXPIRED)
    if draft.owner_id != owner_id:
        raise MatchEditError("You cannot interact with another user's components.")
    return draft


async def store_match_edit(draft: MatchEditDraft, edited: ResultRecordSnapshot) -> MatchEditDraft:
    """Replace the draft's edits; a second click on an older card fails instead of undoing this one."""
    result = await MatchEditDraft.get_pymongo_collection().update_one(
        {"_id": draft.id, "revision": draft.revision, "expires_at": {"$gt": datetime.now(UTC)}},
        {"$set": {"edited": edited.model_dump(), "expires_at": _expiry()}, "$inc": {"revision": 1}},
    )
    if not result.matched_count:
        raise MatchEditError(EXPIRED)
    draft.edited, draft.revision = edited, draft.revision + 1
    return draft


# Saving.

async def _require_no_winner_rewards(record: ResultRecordSnapshot) -> None:
    source = (record.operation_key or "").partition(":")[0]
    if not source:
        return
    award = await TokenAward.get_pymongo_collection().find_one(
        {"source": source, "kind": "activity_reward", "paid": {"$gt": 0}}, {"_id": 1})
    stake = await ParticipantStake.get_pymongo_collection().find_one(
        {"_id": source, "state": {"$in": ["locked", "settled"]}}, {"_id": 1})
    if award or stake:
        raise MatchEditError("This match paid tokens by its winner, so its winner can't change here. "
                             "Use `/match resubmit` in its thread instead.")


async def source_match(record_id: str, operation_key: str | None) -> Match | None:
    """The match a recorded result came from, also while `/match resubmit` holds it as the previous record."""
    # A result's record key starts with its match's ID; older records without a key are found by their ID.
    source = (operation_key or "").partition(":")[0]
    if PydanticObjectId.is_valid(source):
        return await Match.get(source)
    return await Match.find_one({"$or": [{"result_operation.previous_record.id": record_id},
                                         {"recorded_match_id": record_id}]})


async def save_match_edit(draft: MatchEditDraft, data_generation: int) -> MatchEditDraft:
    """Write the edits and move each player's Elo by the change in their Elo change; the draft then shows them saved."""
    original, edited = draft.original, draft.edited
    if edited == original:
        raise MatchEditError("There are no changes to save.")

    records = RecordedMatch.get_pymongo_collection()
    async with AsyncExitStack() as locks:
        # The same locks, in the same order, as deleting the match: the record, then its match or manual result.
        await locks.enter_async_context(RESULT_FINALIZATION_LOCKS.setdefault(f"record:{original.id}", anyio.Lock()))
        raw = await records.find_one({"_id": original.id}, {"manual_submission_key": 1})
        if raw is None:
            raise MatchEditError(CHANGED)
        manual_key = raw.get("manual_submission_key")
        related = None if manual_key else await source_match(original.id, original.operation_key)
        if related or manual_key:
            await locks.enter_async_context(
                RESULT_FINALIZATION_LOCKS.setdefault(related.token if related else manual_key, anyio.Lock()))
        if related and (related := await Match.get(related.id)):
            operation = related.result_operation
            if operation and not operation.completed and not operation.cancelled:
                raise MatchEditError("A new result for this match is being recorded. Try again once it finishes.")
        # Read under every lock, so no result recording, resubmission or deletion is part-way through.
        raw = await records.find_one({"_id": original.id})
        if raw is None or _record_snapshot(raw) != original:
            raise MatchEditError(CHANGED)
        # A finished result has paid its rewards by now; one that has not started cannot pay this record.
        if any(original.players[user].won != stats.won for user, stats in edited.players.items()):
            await _require_no_winner_rewards(original)
        await locks.enter_async_context(PLAYER_DATA_BOUNDARY.write(data_generation))

        reference = DBRef(records.name, original.id)

        async def write(session) -> dict[str, int]:
            result = await records.update_one(
                {"_id": original.id, "time": raw["time"], "is_challenge": raw.get("is_challenge"),
                 "players": raw["players"]},
                {"$set": {"time": edited.time, "is_challenge": edited.is_challenge,
                          "players": {user: stats.model_dump() for user, stats in edited.players.items()}}},
                session=session,
            )
            if not result.matched_count:
                raise MatchEditError(CHANGED)
            await sync_linked_defenses(original, edited, session)
            # Elo and the statistics derived from the history change in the same commit as the record.
            elos = {}
            players = Player.get_pymongo_collection()
            for user, stats in edited.players.items():
                player = await players.find_one({"user_id": user, "matches": reference}, {"matches": 1},
                                                session=session)
                if player is None:
                    continue
                history = [_record_snapshot(row) async for row in records.find(
                    {"_id": {"$in": [ref.id for ref in player["matches"]]}}, session=session)]
                new_elo = {"$add": ["$elo", stats.elo_change - original.players[user].elo_change]}
                player = await players.find_one_and_update(
                    {"_id": player["_id"]},
                    [{"$set": {"elo": new_elo, "highest_elo": {"$max": ["$highest_elo", new_elo]},
                               **player_statistics(history, user)}}],
                    projection={"elo": 1}, return_document=ReturnDocument.AFTER, session=session,
                )
                elos[user] = player["elo"]
            return elos

        elos = await transaction(write)

    # The match is saved, so the card shows it saved even if this editor expired or changed meanwhile;
    # an edit made in another modal during the save stays as the next unsaved change.
    current = await MatchEditDraft.get_pymongo_collection().find_one_and_update(
        {"_id": draft.id},
        {"$set": {"original": edited.model_dump(), "elos": elos, "expires_at": _expiry()}, "$inc": {"revision": 1}},
        return_document=ReturnDocument.AFTER,
    )
    if current is not None:
        return MatchEditDraft.model_validate(current)
    draft.original, draft.elos, draft.revision = edited, elos, draft.revision + 1
    return draft
