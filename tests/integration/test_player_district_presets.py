"""District presets in `/player settings` against real MongoDB, on player documents without the preset
fields, or with them null. Each choice must leave two 3-item lists that still load as a Player."""
import unittest
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import interactions as ipy
from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.db import BaseLayout, Player
from elo_bot.extensions.player import PlayerCommands
from tests._contexts import private_reply_context
from tests.integration._mongo import disposable_mongo_uri

OWNER = "111"
# The stored shapes: both fields missing, one missing, both null.
STORED_SHAPES = {
    "missing secondary": {"district_presets": [None, None, None]},
    "missing primary": {"secondary_district_presets": [None, None, None]},
    "both missing": {},
    "both null": {"district_presets": None, "secondary_district_presets": None},
}
UNSET = [None, None, None]


class TestDistrictPresetsOnStoredDocuments(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                       serverSelectionTimeoutMS=2000, tz_aware=True)
        self.database = self.client[f"district_presets_test_{uuid4().hex}"]
        await init_beanie(database=self.database, document_models=[Player, BaseLayout])
        self.cog = PlayerCommands(MagicMock())

    async def asyncTearDown(self) -> None:
        await self.client.drop_database(self.database.name)
        await self.client.close()

    async def insert_raw(self, shape: dict) -> None:
        await Player.get_pymongo_collection().delete_many({})
        await Player.get_pymongo_collection().insert_one(
            {"_id": OWNER, "user_id": OWNER, "tag": "#A", "elo": 1000, "highest_elo": 1000, **shape})

    async def pick(self, target: str, value: str) -> list[str]:
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"districts|{target}|{OWNER}|0", values=[value],
                        message=None, send=AsyncMock(), edit_origin=AsyncMock())
        ctx.author.id = int(OWNER)
        await self.cog.districts_select.callback.func(self.cog, private_reply_context(ctx))
        ctx.send.assert_not_awaited()
        card = ctx.edit_origin.await_args.kwargs["components"][0]
        return [option.value for row in card.components if isinstance(row, ipy.ActionRow)
                for select in row.components if isinstance(select, ipy.StringSelectMenu)
                for option in select.options if option.default]

    async def stored(self) -> tuple[list, list]:
        raw = await Player.get_pymongo_collection().find_one({"_id": OWNER})
        player = await Player.find_one(Player.user_id == OWNER)
        self.assertEqual((player.district_presets, player.secondary_district_presets),
                         (raw["district_presets"], raw["secondary_district_presets"]))
        return raw["district_presets"], raw["secondary_district_presets"]

    async def test_choosing_a_district(self) -> None:
        for name, shape in STORED_SHAPES.items():
            with self.subTest(name):
                await self.insert_raw(shape)
                shown = await self.pick("1", "Golem Quarry")
                self.assertEqual(await self.stored(), ([None, "Golem Quarry", None], UNSET))
                self.assertEqual(shown, ["none", "Golem Quarry", "none"])

    async def test_choosing_wizard_valley_and_a_fallback(self) -> None:
        for name, shape in STORED_SHAPES.items():
            with self.subTest(name):
                await self.insert_raw(shape)
                await self.pick("0", "Wizard Valley")
                shown = await self.pick("fallback0", "Skeleton Park")
                self.assertEqual(await self.stored(), (["Wizard Valley", None, None], ["Skeleton Park", None, None]))
                self.assertEqual(shown, ["Wizard Valley", "Skeleton Park", "none", "none"])

    async def test_clearing_a_slot(self) -> None:
        for name, shape in STORED_SHAPES.items():
            with self.subTest(name):
                await self.insert_raw(shape)
                shown = await self.pick("2", "none")
                self.assertEqual(await self.stored(), (UNSET, UNSET))
                self.assertEqual(shown, ["none", "none", "none"])


if __name__ == "__main__":
    unittest.main()
