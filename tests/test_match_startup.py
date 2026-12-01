import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pymongo.errors import AutoReconnect

from elo_bot.extensions import match


class TestMatchStartup(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cog = MagicMock()
        self.cog.bot.user.id = match.BOT_ID
        for name in (
            "inactive_threads_delete", "auto_match_confirm", "auto_match_cancel", "match_confirmation_remind",
            "base_notify", "host_notify", "match_data_clean_up", "repair_match_publications",
            "update_clan_availability_embed", "update_hosting_queue_embed", "create_matches",
        ):
            setattr(self.cog, name, AsyncMock(start=MagicMock()))
        self.sync = self.enterContext(patch.object(match, "sync_base_store_slots", new_callable=AsyncMock))
        self.state = self.enterContext(patch.object(match.ServerState, "current", new_callable=AsyncMock))
        self.resume = self.enterContext(patch.object(match, "resume_chat_resets", new_callable=AsyncMock))

    async def test_matchmaking_delay_uses_elapsed_days_and_bounds_clock_skew(self) -> None:
        now = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
        with patch.object(match, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            for elapsed, expected_delay in ((900, 9900), (25 * 3600, None), (-600, 10800)):
                with self.subTest(elapsed=elapsed), patch.object(match.asyncio, "sleep", new_callable=AsyncMock) as sleep:
                    self.state.return_value = SimpleNamespace(last_matching=now.timestamp() - elapsed)
                    self.cog.create_matches.reset_mock()

                    async def match_after_delay():
                        if expected_delay is None:
                            sleep.assert_not_awaited()
                        else:
                            sleep.assert_awaited_once_with(expected_delay)

                    self.cog.create_matches.side_effect = match_after_delay
                    await match.MatchCommands.on_start.callback(self.cog)

                    self.cog.create_matches.assert_awaited_once()
                    self.cog.create_matches.start.assert_called_once()

    async def test_each_periodic_task_starts_right_after_its_first_run(self) -> None:
        self.state.return_value = SimpleNamespace(last_matching=None)
        events = []
        names = ("inactive_threads_delete", "auto_match_confirm", "auto_match_cancel", "match_confirmation_remind",
                 "base_notify", "host_notify", "match_data_clean_up", "repair_match_publications",
                 "update_clan_availability_embed", "update_hosting_queue_embed", "create_matches")
        for name in names:
            task = getattr(self.cog, name)
            task.side_effect = lambda name=name: events.append(("run", name))
            task.start.side_effect = lambda name=name: events.append(("start", name))

        await match.MatchCommands.on_start.callback(self.cog)

        # A target due before a task's first periodic run is only caught if the timer starts right away.
        for name in names:
            with self.subTest(task=name):
                self.assertEqual(events.index(("start", name)), events.index(("run", name)) + 1)

    async def test_failed_startup_database_calls_do_not_stop_periodic_tasks(self) -> None:
        self.sync.side_effect = AutoReconnect("slot sync failed")
        self.resume.side_effect = AutoReconnect("chat reset read failed")
        self.state.side_effect = AutoReconnect("state read failed")

        async def check_previous_task_started():
            self.cog.auto_match_confirm.start.assert_called_once()

        self.cog.auto_match_cancel.side_effect = check_previous_task_started
        with self.assertLogs() as logs:
            await match.MatchCommands.on_start.callback(self.cog)

        self.assertEqual(len(logs.records), 3)
        self.cog.raid_weekend_start_notify.start.assert_called_once()
        self.cog.raid_weekend_auto_store.start.assert_called_once()
        self.cog.update_hosting_queue_embed.start.assert_called_once()
        self.cog.create_matches.assert_not_awaited()
        self.cog.create_matches.start.assert_called_once()
