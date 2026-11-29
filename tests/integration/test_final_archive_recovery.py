from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy

from elo_bot.db import EloFinal
from elo_bot.extensions.final.status import Status
from elo_bot.features.finals.lifecycle import confirm_bracket, request_cancellation
from elo_bot.features.finals.matches import prepare_match
from tests.integration._final_fixture import FinalScenarioCase


class TestFinalArchiveRecovery(FinalScenarioCase):
    async def test_restarts_after_committed_cancel_retries_failed_thread_and_skips_archived_sibling(self):
        final = await confirm_bracket(await self.roster(8), "manager")
        for node, thread_id in (("QF1", 701), ("QF2", 702), ("QF3", 703), ("QF4", 704)):
            source = await prepare_match(final, node)
            await source.set({"thread": str(thread_id)})

        # The cancellation commits and the process stops before issuing any Discord requests.
        await request_cancellation(final, "Aborted fixture")
        initial = await EloFinal.get(final.id)
        self.assertTrue(initial.thread_archive_pending)
        self.assertIsNotNone(initial.thread_cleanup_at)
        channels = {
            thread_id: {"id": str(thread_id), "type": 12, "guild_id": str(final.guild_id),
                        "parent_id": str(final.channel_id if thread_id != 703 else final.channel_id + 1),
                        "owner_id": "42", "name": f"match-{thread_id}",
                        "thread_metadata": {"archived": False, "locked": False, "auto_archive_duration": 10080}}
            for thread_id in (701, 702, 703)
        }
        failed_once = False

        async def fetch(thread_id):
            if int(thread_id) not in channels:
                raise ipy.errors.NotFound(MagicMock(status=404, reason="Not Found"))
            return deepcopy(channels[int(thread_id)])

        async def patch_thread(thread_id, payload, reason):
            nonlocal failed_once
            thread_id = int(thread_id)
            self.assertEqual((payload["archived"], payload["locked"]), (True, True))
            if thread_id == 701 and not failed_once:
                failed_once = True
                raise ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
            channels[thread_id]["thread_metadata"].update(archived=True, locked=True)
            return deepcopy(channels[thread_id])

        bot = ipy.Client()
        bot._user = SimpleNamespace(id=42)
        bot.http.get_channel = AsyncMock(side_effect=fetch)
        bot.http.modify_channel = AsyncMock(side_effect=patch_thread)
        cog_after_restart = SimpleNamespace(bot=bot)

        with self.assertLogs("elo_bot.features.finals.thread_archival", level="ERROR") as logs:
            await Status._retry_final_archives(cog_after_restart)
        self.assertTrue(any("703" in message for message in logs.output))
        self.assertTrue((await EloFinal.get(final.id)).thread_archive_pending)
        self.assertFalse(channels[701]["thread_metadata"]["archived"])
        self.assertTrue(channels[702]["thread_metadata"]["archived"])
        self.assertFalse(channels[703]["thread_metadata"]["archived"])
        self.assertEqual([int(item.args[0]) for item in bot.http.modify_channel.await_args_list], [701, 702])

        channels[703]["parent_id"] = str(final.channel_id)
        await Status._retry_final_archives(cog_after_restart)
        saved = await EloFinal.get(final.id)
        self.assertFalse(saved.thread_archive_pending)
        self.assertEqual(saved.thread_cleanup_at, initial.thread_cleanup_at)
        self.assertEqual([int(item.args[0]) for item in bot.http.modify_channel.await_args_list], [701, 702, 701, 703])
        for channel in channels.values():
            self.assertTrue(channel["thread_metadata"]["archived"])
            self.assertTrue(channel["thread_metadata"]["locked"])
        get_count = bot.http.get_channel.await_count
        await Status._retry_final_archives(cog_after_restart)
        self.assertEqual(bot.http.get_channel.await_count, get_count)
