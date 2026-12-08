"""A layout removed with `/base remove` stops being anyone's preset, against real MongoDB and stored preset shapes:
a copy of the layout (how presets are written) and a reference (older presets)."""
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy
from bson import DBRef

from elo_bot.db import BaseLayout, Player
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.matches.lifecycle import _current_preset_layouts
from tests._contexts import answer_prompt
from tests.integration._final_fixture import FinalMongoCase

LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
DISTRICT = "Barbarian Camp"


class TestRemovedBasePresets(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.base = BaseLayout(district=DISTRICT, link=LINK, image_url="i", expiration_date=4_000_000_000,
                               quality="Private", builder_id="1")
        await self.base.insert()
        self.other = BaseLayout(district="Skeleton Park", link=LINK + "B", image_url="i",
                                expiration_date=4_000_000_000, quality="Private", builder_id="1")
        await self.other.insert()
        copy = await BaseLayout.get_pymongo_collection().find_one({"_id": self.base.id})
        reference = DBRef(BaseLayout.get_pymongo_collection().name, self.base.id)
        other_copy = await BaseLayout.get_pymongo_collection().find_one({"_id": self.other.id})
        players = Player.get_pymongo_collection()
        # Legacy player rows: no district presets, a preset copy or a reference, and an unrelated preset.
        await players.insert_one({"_id": "1", "user_id": "1", "tag": "#A", "elo": 1000, "highest_elo": 1000,
                                  "base_presets": {DISTRICT: copy, "Skeleton Park": other_copy}})
        await players.insert_one({"_id": "2", "user_id": "2", "tag": "#B", "elo": 1000, "highest_elo": 1000,
                                  "base_presets": {DISTRICT: reference}})

    async def presets(self) -> list[Player]:
        return await Player.find_all().sort("user_id").to_list()

    async def test_a_removed_layout_is_not_used_for_new_matches(self):
        self.assertEqual(set(await _current_preset_layouts(await self.presets())), {self.base.id, self.other.id})
        await BaseLayout.get_pymongo_collection().delete_one({"_id": self.base.id})

        self.assertEqual(set(await _current_preset_layouts(await self.presets())), {self.other.id})

    async def test_base_remove_clears_every_preset_naming_it(self):
        cog = BaseCommands(MagicMock())
        ctx = MagicMock(spec=ipy.SlashContext, id=5, defer=AsyncMock())
        answer_prompt(ctx, "confirm")
        await cog.base_remove.callback.func(cog, ctx, base_link=LINK)

        first, second = await self.presets()
        self.assertIsNone(first.base_presets[DISTRICT])
        self.assertEqual(first.base_presets["Skeleton Park"].id, self.other.id)
        self.assertIsNone(second.base_presets[DISTRICT])
