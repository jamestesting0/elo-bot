"""The match-making toggle against real MongoDB, on a server state stored before `queue_disabled` existed."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.config.emojis import IMPORTANT_EMOJI
from elo_bot.core.finals import FinalError
from elo_bot.features.queue.policy import AdmissionLock
from elo_bot.db import ServerState
from elo_bot.db.system_models import SERVER_STATE_ID
from elo_bot.extensions.queue import QueueCommands
from tests.integration._mongo import disposable_mongo_uri


class TestQueueToggleState(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                       serverSelectionTimeoutMS=2000)
        self.database = self.client[f"queue_toggle_test_{uuid4().hex}"]
        await init_beanie(database=self.database, document_models=[ServerState])
        await ServerState.get_pymongo_collection().insert_one({"_id": SERVER_STATE_ID, "last_matching": 0})
        self.cog = QueueCommands(MagicMock())
        self.enterContext(patch.object(QueueCommands, "_queue_view", new=AsyncMock(return_value=(MagicMock(), []))))

    async def asyncTearDown(self) -> None:
        await self.client.drop_database(self.database.name)
        await self.client.close()

    async def click(self, target: str) -> str:
        ctx = MagicMock(custom_id=f"queue_matchmaking|{target}", defer=AsyncMock(), edit_origin=AsyncMock())
        await self.cog.queue_matchmaking_toggle.callback.func(self.cog, ctx)
        return ctx.edit_origin.await_args.kwargs["content"]

    async def stored(self) -> bool:
        return (await ServerState.current()).queue_disabled

    async def test_a_legacy_state_counts_as_enabled_and_a_stale_view_does_not_flip_it(self):
        self.assertEqual(await self.click("disable"), "")
        self.assertTrue(await self.stored())
        # A second view drawn while match-making was enabled still offers Disable.
        self.assertEqual(await self.click("disable"), f"{IMPORTANT_EMOJI} This changed since the panel opened.")
        self.assertTrue(await self.stored())
        self.assertEqual(await self.click("enable"), "")
        self.assertFalse(await self.stored())
        self.assertEqual(await self.click("enable"), f"{IMPORTANT_EMOJI} This changed since the panel opened.")
        self.assertFalse(await self.stored())

    async def test_game_and_bot_share_admission(self):
        gate = AdmissionLock()
        await gate.enable()
        state = ServerState.get_pymongo_collection()
        admission = {"_id": SERVER_STATE_ID, "bcc_busy": {"$exists": False}, "bcc_protocol": 1}
        update = {"$set": {"bcc_slots.111.ranked": {"other": "222"}}}
        async with gate:
            self.assertFalse((await state.update_one(admission, update)).matched_count)
        self.assertTrue((await state.update_one(admission, update)).matched_count)
        self.assertEqual(await gate.slots("111"), {"ranked": {"other": "222"}})
        self.assertFalse(await gate.slots("222"))
        with self.assertRaises(FinalError):
            await gate.guard_identity("111", None)
        await gate.guard_identity("222", None)
