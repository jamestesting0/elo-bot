import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.discord.channels import ChannelLookupUnverified, fetch_existing_channel
from elo_bot.extensions.final.confirmations import Confirmations
from elo_bot.extensions.final.status import Status
from elo_bot.db import EloFinal, Match


class TestFinalThreadLookup(unittest.IsolatedAsyncioTestCase):
    async def test_missing_sibling_does_not_block_archive_or_scheduled_deletion(self):
        live = SimpleNamespace(id=456, delete=AsyncMock(), edit=AsyncMock())
        missing = ipy.errors.NotFound(MagicMock(status=404, reason="Not Found"), text="Unknown Channel")
        cache = SimpleNamespace(fetch_channel=AsyncMock(side_effect=[missing, live, missing, live]))
        bot = SimpleNamespace(cache=cache)
        cog = Confirmations()
        cog.bot = bot

        async def fetch(channel_id, *, force=False):
            return await ipy.Client.fetch_channel(bot, channel_id, force=force)

        bot.fetch_channel = fetch
        edition = SimpleNamespace(id="edition", season_number=7, thread_cleanup_at=1)
        matches = SimpleNamespace(to_list=AsyncMock(return_value=[
            SimpleNamespace(thread="123"), SimpleNamespace(thread="456"), SimpleNamespace(thread="123"),
        ]))
        finals = SimpleNamespace(to_list=AsyncMock(return_value=[edition]))
        collection = SimpleNamespace(update_one=AsyncMock())
        with patch.object(Match, "find", return_value=matches), patch.object(EloFinal, "find", return_value=finals), \
                patch.object(EloFinal, "get_pymongo_collection", return_value=collection):
            note = await cog._archive_threads(await cog._open_final_threads(edition), edition.thread_cleanup_at)
            self.assertIn("will be deleted", note)
            await Status._delete_expired_threads(cog)

        live.edit.assert_awaited_once_with(archived=True, locked=True)
        live.delete.assert_awaited_once()
        collection.update_one.assert_awaited_once_with({"_id": edition.id}, {"$set": {"thread_cleanup_at": None}})
        self.assertEqual(cache.fetch_channel.await_count, 4)
        cache.fetch_channel.assert_any_await(123, force=True)

    async def test_lookup_does_not_normalize_forbidden_or_timeout_to_missing(self):
        forbidden = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        missing = ipy.errors.NotFound(MagicMock(status=404, reason="Not Found"))
        bot = ipy.Client()
        bot.http.get_channel = AsyncMock(side_effect=[missing, forbidden, TimeoutError()])
        logger = bot.cache.logger
        with self.assertLogs(logger.name, level="WARNING"):
            self.assertIsNone(await fetch_existing_channel(bot, 123))
            with self.assertRaises(ChannelLookupUnverified):
                await fetch_existing_channel(bot, 123)
        with self.assertRaises(TimeoutError):
            await fetch_existing_channel(bot, 123)
