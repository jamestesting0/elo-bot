import unittest
from unittest.mock import AsyncMock, MagicMock

from pymongo import ReplaceOne

from elo_bot.app.backups import backup_collection


class TestDatabaseBackup(unittest.IsolatedAsyncioTestCase):
    async def test_sync_batches_ordered_upserts_before_deleting_only_stale_ids(self) -> None:
        docs = [{"_id": n, "value": f"source-{n}"} for n in range(501)]
        source, destination = MagicMock(), MagicMock()
        source.find.return_value.__aiter__.return_value = docs
        cursor = destination.find.return_value.sort.return_value
        cursor.__aiter__.return_value = [{"_id": n} for n in range(-501, 501)]
        destination.bulk_write = AsyncMock()

        async def delete_after_replacements(query):
            self.assertEqual(destination.bulk_write.await_count, 2)
            self.assertLessEqual(len(query["_id"]["$in"]), 500)

        destination.delete_many = AsyncMock(side_effect=delete_after_replacements)
        await backup_collection({"players": source}, {"players": destination}, "players")

        source.find.assert_called_once()
        destination.find.assert_called_once_with({}, {"_id": 1})
        writes = destination.bulk_write.await_args_list
        self.assertEqual([len(write.args[0]) for write in writes], [500, 1])
        self.assertTrue(all(write.kwargs["ordered"] for write in writes))
        self.assertEqual(
            [op for write in writes for op in write.args[0]],
            [ReplaceOne({"_id": doc["_id"]}, doc, upsert=True) for doc in docs],
        )
        self.assertEqual(
            [item for delete in destination.delete_many.await_args_list for item in delete.args[0]["_id"]["$in"]],
            list(range(-501, 0)),
        )
