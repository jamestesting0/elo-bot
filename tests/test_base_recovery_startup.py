import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from elo_bot.config.ids import BOT_ID
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.fingerprints.service import FingerprintService


class TestBaseRecoveryStartup(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_failure_still_runs_a_tick_and_shutdown_closes_workers(self):
        service = FingerprintService(None, "test")
        service.clean_abandoned = AsyncMock(side_effect=OSError("cleanup failed"))
        ticked = asyncio.Event()
        service.tick = AsyncMock(side_effect=ticked.set)
        service.cpu.close = AsyncMock()
        service.gpu.close = AsyncMock()
        with self.assertLogs(level="ERROR") as logs:
            service.start()
            try:
                await asyncio.wait_for(ticked.wait(), 2)
            finally:
                await service.close()
        self.assertIn("continuing recovery", logs.output[0])
        service.tick.assert_awaited_once()
        service.cpu.close.assert_awaited_once()
        service.gpu.close.assert_awaited_once()

    async def test_start_replaces_dead_recovery_and_close_attempts_both_workers(self):
        service = FingerprintService(None, "test")
        recovery = asyncio.Event()

        async def first_failure():
            raise OSError("unexpected recovery failure")

        service.run = first_failure
        with self.assertLogs(level="ERROR") as logs:
            service.start()
            stopped = service.loop_task
            with self.assertRaises(OSError):
                await stopped
        self.assertIn("stopped unexpectedly", logs.output[0])
        service.run = recovery.wait
        service.cpu.close = AsyncMock(side_effect=OSError("CPU close failed"))
        service.gpu.close = AsyncMock()
        service.start()
        self.assertIsNot(stopped, service.loop_task)
        with self.assertRaisesRegex(OSError, "CPU close failed"):
            await service.close()
        service.gpu.close.assert_awaited_once()

    async def test_renewal_is_scheduled_before_slow_initial_warning_and_survives_its_failure(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def warning():
            entered.set()
            await release.wait()
            raise OSError("first expiration warning failed")

        bot = SimpleNamespace(base_fingerprints=SimpleNamespace(start=Mock()), user=SimpleNamespace(id=BOT_ID))
        cog = SimpleNamespace(bot=bot, warm_builder_names=AsyncMock(),
                              _log_builder_names_failure=Mock(), refresh_similarity_buttons=Mock(),
                              base_expiration_warning=AsyncMock(side_effect=warning))
        cog.base_expiration_warning.start = Mock()
        with self.assertLogs(level="ERROR") as logs, patch("builtins.print"):
            startup = asyncio.create_task(BaseCommands.on_start.callback(cog))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                cog.base_expiration_warning.start.assert_called_once()
                bot.base_fingerprints.start.assert_called_once()
            finally:
                release.set()
                await startup
        self.assertIn("periodic warnings remain scheduled", logs.output[0])
