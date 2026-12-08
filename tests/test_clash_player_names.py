import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import coc

from elo_bot.app.clash_client import PlayerNameCachingClient


class TestClashPlayerNames(unittest.IsolatedAsyncioTestCase):
    async def test_successful_reads_refresh_only_the_linked_players_name(self):
        records = {"#P1": {"tag": "#P1", "last_known_name": "Old", "elo": 1000}}

        async def update_one(query, update):
            if record := records.get(query["tag"]):
                record.update(update["$set"])

        collection = SimpleNamespace(update_one=AsyncMock(side_effect=update_one))
        client = object.__new__(PlayerNameCachingClient)
        accounts = [SimpleNamespace(tag="#P1", name="New"), SimpleNamespace(tag="#OTHER", name="Other")]
        with patch.object(coc.EventsClient, "get_player", new=AsyncMock(side_effect=accounts)), \
                patch("elo_bot.app.clash_client.Player.get_pymongo_collection", return_value=collection):
            await client.get_player("#P1")
            await client.get_player("#OTHER")

        self.assertEqual(records, {"#P1": {"tag": "#P1", "last_known_name": "New", "elo": 1000}})

    async def test_failed_read_does_not_change_the_cached_name(self):
        collection = SimpleNamespace(update_one=AsyncMock())
        client = object.__new__(PlayerNameCachingClient)
        with patch.object(coc.EventsClient, "get_player", new=AsyncMock(side_effect=coc.Maintenance(503))), \
                patch("elo_bot.app.clash_client.Player.get_pymongo_collection", return_value=collection):
            with self.assertRaises(coc.Maintenance):
                await client.get_player("#P1")
        collection.update_one.assert_not_awaited()
