import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from pymongo.errors import PyMongoError

from elo_bot.extensions import tokens
from elo_bot.extensions.final import status


class TestFinalRecoveryTasks(unittest.IsolatedAsyncioTestCase):
    async def test_backfill_database_failure_still_starts_every_task_and_propagates(self):
        error = PyMongoError("database unavailable")
        cog = MagicMock()
        callback = status.Status.on_start.callback
        with patch.object(status, "backfill_wallets", AsyncMock(side_effect=error)):
            with self.assertRaises(PyMongoError) as caught:
                await getattr(callback, "func", callback)(cog)

        self.assertIs(caught.exception, error)
        self.assertEqual(cog.mock_calls, [call.recover_pending_finals.start(), call.prepare_final_scouting.start(),
                                          call.refresh_final_scoreboards.start()])

    async def test_overlapping_final_sweep_does_not_repeat_cleanup(self):
        callback = status.Status.recover_pending_finals.callback
        sweep = getattr(callback, "func", callback)
        cog = SimpleNamespace(_retire_invitations=AsyncMock(), _delete_expired_threads=AsyncMock(),
                              _retry_final_archives=AsyncMock())
        edition = SimpleNamespace(active=True, id="active")

        async def recover(_edition):
            if cog._recover.await_count == 1:
                await sweep(cog)
            return []

        cog._recover = AsyncMock(side_effect=recover)
        with patch.object(status.EloFinal, "find", return_value=SimpleNamespace(to_list=AsyncMock(return_value=[edition]))):
            await sweep(cog)

        cog._recover.assert_awaited_once_with(edition)
        cog._retry_final_archives.assert_awaited_once()
        cog._retire_invitations.assert_awaited_once()
        cog._delete_expired_threads.assert_awaited_once()

    async def test_token_sweep_skips_overlap_and_continues_after_a_step_fails(self):
        callback = tokens.TokenCommands.recover_token_work.callback
        sweep = getattr(callback, "func", callback)
        cog = SimpleNamespace(bot=MagicMock())
        steps = MagicMock()
        overlap_attempted = False

        async def recover():
            nonlocal overlap_attempted
            if not overlap_attempted:
                overlap_attempted = True
                await sweep(cog)

        steps.awards = AsyncMock(side_effect=recover)
        steps.stakes = AsyncMock()
        steps.codes = AsyncMock(side_effect=PyMongoError("codes unavailable"))
        steps.queue = AsyncMock()
        steps.exp = AsyncMock()
        with patch.multiple(tokens, recover_awards=steps.awards, recover_stakes=steps.stakes,
                            release_orphan_queue_items=steps.queue, recover_exp=steps.exp), \
                patch.object(tokens.items, "release_expired_codes", steps.codes), self.assertLogs(level="ERROR") as logs:
            await sweep(cog)

        self.assertEqual(steps.mock_calls, [call.awards(), call.stakes(cog.bot), call.codes(), call.queue(), call.exp()])
        self.assertIsInstance(logs.records[0].exc_info[1], PyMongoError)
