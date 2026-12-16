from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

from elo_bot.db.thread_cleanup_models import DeletedThreadCleanup
from elo_bot.features.matches import thread_cleanup


def stub_thread_cleanup_journal(case):
    rows = {}

    async def upsert(query, update, *, upsert):
        assert upsert
        rows[query["_id"]] = deepcopy(update["$set"])

    async def delete(query):
        rows.pop(query["_id"], None)

    async def read():
        return [DeletedThreadCleanup.model_construct(id=key, **deepcopy(row)) for key, row in rows.items()]

    case.enterContext(patch.object(DeletedThreadCleanup, "get_pymongo_collection", return_value=MagicMock(
        update_one=AsyncMock(side_effect=upsert), delete_one=AsyncMock(side_effect=delete),
    )))
    case.enterContext(patch.object(DeletedThreadCleanup, "find_all", return_value=MagicMock(
        to_list=AsyncMock(side_effect=read),
    )))
    case.enterContext(patch.object(thread_cleanup, "release_practice_retries_for_thread", new=AsyncMock()))
    return rows
