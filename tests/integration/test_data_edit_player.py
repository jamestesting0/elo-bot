"""`/data edit player` against real MongoDB, on a player document stored before the newer player fields existed."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.config.ids import LVL1_ROLES
from elo_bot.db import BaseLayout, Player
from elo_bot.extensions.data import DataCommands
from tests.integration._mongo import disposable_mongo_uri

OWNER = "111"
LEGACY = {"_id": OWNER, "user_id": OWNER, "tag": "#A", "elo": 1000, "highest_elo": 1100}


class TestDataEditPlayerOnLegacyDocuments(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                       serverSelectionTimeoutMS=2000, tz_aware=True)
        self.database = self.client[f"data_edit_player_test_{uuid4().hex}"]
        await init_beanie(database=self.database, document_models=[Player, BaseLayout])
        await Player.get_pymongo_collection().insert_one(dict(LEGACY))
        self.cog = DataCommands(MagicMock(ext={}))
        self.user = MagicMock(id=int(OWNER))
        self.user.__str__.return_value = "Nova"

    async def asyncTearDown(self) -> None:
        await self.client.drop_database(self.database.name)
        await self.client.close()

    async def edit(self, **fields) -> MagicMock:
        ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: int(role) == int(LVL1_ROLES[0])
        await self.cog.data_edit_player.callback.func(self.cog, ctx, self.user, **fields)
        return ctx

    async def stored(self) -> dict:
        self.assertIsNotNone(await Player.find_one(Player.user_id == OWNER))
        return await Player.get_pymongo_collection().find_one({"_id": OWNER})

    async def test_raising_elo_never_lowers_a_highest_elo_raised_after_the_read(self):
        read = Player.find_one

        async def read_then_record_a_win(*args, **kwargs):
            player = await read(*args, **kwargs)
            # A result recorded while the command runs raises the stored highest Elo past the edit.
            await Player.get_pymongo_collection().update_one({"_id": OWNER}, {"$set": {"highest_elo": 1400}})
            return player

        with patch.object(Player, "find_one", new=read_then_record_a_win):
            ctx = await self.edit(elo=1300, priority=True)

        stored = await self.stored()
        self.assertEqual((stored["elo"], stored["highest_elo"], stored["priority"]), (1300, 1400, True))
        # The reply lists what is stored; the untouched highest Elo is not claimed as changed.
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} **Nova**'s player data is now changed.\n"
            "**Elo:** `1000` → `1300`\n**Priority:** `False` → `True`", ephemeral=True)

    async def test_raising_elo_above_the_stored_highest_lifts_it(self):
        ctx = await self.edit(elo=1250)

        stored = await self.stored()
        self.assertEqual((stored["elo"], stored["highest_elo"]), (1250, 1250))
        self.assertNotIn("priority", stored)
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} **Nova**'s player data is now changed.\n"
            "**Elo:** `1000` → `1250`\n**Highest Elo:** `1100` → `1250`", ephemeral=True)

    async def test_an_explicit_highest_elo_is_written_as_chosen(self):
        await self.edit(elo=900, highest_elo=950)
        stored = await self.stored()
        self.assertEqual((stored["elo"], stored["highest_elo"]), (900, 950))


if __name__ == "__main__":
    unittest.main()
