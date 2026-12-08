"""The private-base panel names a preset by its layout id, on raw legacy-shaped player documents: an embedded copy of
the layout (whose link may be older than the layout's), a DBRef, or an empty slot."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy
from bson import DBRef

from elo_bot.db import BaseLayout, Player
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.layouts.private import update_private_base_message
from tests.integration._final_fixture import FinalMongoCase

DISTRICT = "Barbarian Camp"
OLD_LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
RENEWED_LINK = OLD_LINK.replace("AAAAA", "BBBBB")


class TestPrivateBasePresets(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        layout = BaseLayout(district=DISTRICT, link=OLD_LINK, image_url="https://example.invalid/a.png",
                            quality="Private", builder_id="111", expiration_date=3_000_000_000)
        await layout.insert()
        self.layout_id = layout.id
        await Player(id="111", user_id="111", tag="#P", elo=1000, highest_elo=1000).insert()
        self.cog = BaseCommands(MagicMock())

    async def store_preset(self, preset) -> None:
        await Player.get_pymongo_collection().update_one({"_id": "111"},
                                                         {"$set": {f"base_presets.{DISTRICT}": preset}})

    async def embedded_copy_then_renewal(self) -> None:
        # Presets are stored as a copy of the layout; renewing the layout later changes only the layout's link.
        copy = await BaseLayout.get_pymongo_collection().find_one({"_id": self.layout_id})
        await self.store_preset(copy)
        await BaseLayout.get_pymongo_collection().update_one({"_id": self.layout_id},
                                                             {"$set": {"link": RENEWED_LINK}})

    def context(self, custom_id: str = "") -> MagicMock:
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=custom_id, defer=AsyncMock(), send=AsyncMock(),
                        edit=AsyncMock(), edit_origin=AsyncMock())
        ctx.author = SimpleNamespace(id=111, mention="<@111>")
        ctx.guild.fetch_member = AsyncMock(return_value=SimpleNamespace(id=111, display_name="Builder"))
        ctx.message = MagicMock(spec=ipy.Message, id=5, timestamp=None, edited_timestamp=None, components=[])
        ctx.message.interaction = SimpleNamespace(user=111)
        return ctx

    async def preset_button(self) -> ipy.Button:
        ctx = self.context()
        await update_private_base_message(ctx, "Any", "Performance", 0)
        row = ctx.edit.await_args.kwargs["components"]
        return next(button for button in row.components if button.label in {"Preset Add", "Preset Remove"})

    async def stored_preset(self):
        return (await Player.get_pymongo_collection().find_one({"_id": "111"}))["base_presets"][DISTRICT]

    async def press(self, button: ipy.Button) -> None:
        await self.cog.p_base_preset.callback.func(self.cog, self.context(button.custom_id))

    async def test_an_embedded_preset_whose_link_was_renewed_shows_remove_and_removes(self):
        await self.embedded_copy_then_renewal()

        button = await self.preset_button()
        self.assertEqual("Preset Remove", button.label)

        await self.press(button)
        self.assertIsNone(await self.stored_preset())
        self.assertEqual("Preset Add", (await self.preset_button()).label)

    async def test_a_dbref_preset_shows_remove_and_removes(self):
        await self.store_preset(DBRef("base_layouts", self.layout_id))

        button = await self.preset_button()
        self.assertEqual("Preset Remove", button.label)

        await self.press(button)
        self.assertIsNone(await self.stored_preset())

    async def test_an_empty_preset_slot_offers_add(self):
        await self.store_preset(None)
        self.assertEqual("Preset Add", (await self.preset_button()).label)
