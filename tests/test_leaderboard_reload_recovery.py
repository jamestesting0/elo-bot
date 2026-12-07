import asyncio
import unittest

import interactions as ipy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pymongo.errors import OperationFailure

from elo_bot.db import Player
from elo_bot.extensions.leaderboard import LeaderboardCommands, _board_text


class TestLeaderboardReloadRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_failed_read_marks_cached_rows_and_recovers_without_new_event(self):
        cog = LeaderboardCommands(MagicMock(ext={}))
        old = SimpleNamespace(user_id="1", matches=[])
        fresh = SimpleNamespace(user_id="2", matches=[])
        cog._player_cache = [old]
        cog._seasons_cache = []
        retry_started = asyncio.Event()
        finish_retry = asyncio.Event()
        count = 0

        async def load():
            nonlocal count
            count += 1
            if count == 1:
                raise OperationFailure("database unavailable")
            retry_started.set()
            await finish_retry.wait()
            return [fresh]

        self.addCleanup(finish_retry.set)
        query = MagicMock(to_list=AsyncMock(side_effect=load))
        with (
            patch.object(Player, "find_all", return_value=query),
            patch("elo_bot.extensions.leaderboard._PLAYER_RELOAD_DELAY", 0.01, create=True),
            patch("elo_bot.extensions.leaderboard.construct_leaderboard_string", new=AsyncMock(return_value="Rows")),
        ):
            cog.request_player_reload()
            await asyncio.wait_for(cog._ranking_task, timeout=2)
            rows, _, _ = await cog._board_rows("Addiction", "All Seasons", -1, 100, 0, [])
            self.assertEqual(rows, [old])
            self.assertIn("Cached results", await _board_text(None, rows, "Addiction", -1, 100))
            await asyncio.wait_for(retry_started.wait(), timeout=2)
            self.assertEqual(count, 2)
            self.assertEqual(await cog.get_players(), [old])
            self.assertEqual(count, 2)

            ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
            ctx.message.components = [ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                                                               label="Refresh", custom_id="lb_refresh"))]
            embed = ipy.Embed(title="**Addiction Leaderboard**")
            embed.add_field(name="**Scope**", value="All Seasons")
            ctx.message.embeds = [embed]
            with patch("elo_bot.extensions.leaderboard.edit_channel_message", new=AsyncMock()) as edit:
                await cog.lb_refresh.callback.func(cog, ctx)
            edit.assert_awaited_once()
            self.assertIn("Cached results", embed.description)
            self.assertNotIn("Last refreshed", embed.description)
            ctx.send.assert_not_awaited()  # the embed's "Cached results" line is the only notice

            finish_retry.set()
            await asyncio.wait_for(cog._ranking_task, timeout=2)
            rows, _, _ = await cog._board_rows("Addiction", "All Seasons", -1, 100, 0, [])
            self.assertEqual(rows, [fresh])
            self.assertEqual(await _board_text(None, rows, "Addiction", -1, 100), "Rows")
            self.assertEqual(count, 2)
