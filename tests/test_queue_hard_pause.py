import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from elo_bot.db import ServerState
from elo_bot.extensions.match import MatchCommands
from elo_bot.extensions.queue import QueueCommands
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK


class TestQueueHardPause(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_task_leaves_waiting_players_until_enabled(self):
        state = SimpleNamespace(queue_disabled=False)
        waiting = ["111", "222"]
        events = []

        async def update(**fields):
            for key, value in fields.items():
                setattr(state, key, value)
            events.append(fields)
            self.assertTrue(QUEUE_OPERATION_LOCK.locked())

        async def pair(_bot):
            self.assertTrue(QUEUE_OPERATION_LOCK.locked())
            self.assertFalse(state.queue_disabled)
            events.append(tuple(waiting))
            waiting.clear()

        bot = MagicMock(ext={})
        match_cog = MatchCommands(bot)
        queue_cog = QueueCommands(bot)
        def click(target):
            return MagicMock(custom_id=f"queue_matchmaking|{target}", defer=AsyncMock(), edit_origin=AsyncMock())

        with (
            patch.object(QueueCommands, "_queue_view", new=AsyncMock(return_value=(MagicMock(), []))),
            patch.object(ServerState, "current", new=AsyncMock(return_value=state)),
            patch.object(ServerState, "update_fields", new=update),
            patch("elo_bot.extensions.match.queue.run_queue_matching_trigger", new=AsyncMock(side_effect=pair)),
        ):
            await queue_cog.queue_matchmaking_toggle.callback.func(queue_cog, click("disable"))
            await match_cog.create_matches.callback.func(match_cog)
            self.assertEqual(waiting, ["111", "222"])
            self.assertEqual(events, [{"queue_disabled": True}])
            await queue_cog.queue_matchmaking_toggle.callback.func(queue_cog, click("enable"))
            await match_cog.create_matches.callback.func(match_cog)

        self.assertEqual(events[:3], [{"queue_disabled": True}, {"queue_disabled": False}, ("111", "222")])
        self.assertIn("last_matching", events[3])
