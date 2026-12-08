"""`/player settings` writes against real MongoDB, on player documents stored before the settings fields existed."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import interactions as ipy
from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.config.emojis import IMPORTANT_EMOJI
from elo_bot.db import BaseLayout, Player
from elo_bot.extensions.player import PlayerCommands
from elo_bot.features.players.preferences import blocked_version
from tests._contexts import private_reply, private_reply_context
from tests.integration._mongo import disposable_mongo_uri

OWNER = "111"
LEGACY = {"_id": OWNER, "user_id": OWNER, "tag": "#A", "elo": 1000, "highest_elo": 1000}


class TestPlayerSettingsOnLegacyDocuments(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                       serverSelectionTimeoutMS=2000, tz_aware=True)
        self.database = self.client[f"player_settings_test_{uuid4().hex}"]
        await init_beanie(database=self.database, document_models=[Player, BaseLayout])
        await Player.get_pymongo_collection().insert_one(dict(LEGACY))
        self.cog = PlayerCommands(MagicMock())
        guild = MagicMock()
        self.enterContext(patch("elo_bot.extensions.player.member_guild", new=AsyncMock(return_value=guild)))
        self.enterContext(patch("elo_bot.extensions.player.fetch_members", new=AsyncMock(
            side_effect=lambda _guild, users: {user: MagicMock(id=int(user)) for user in users})))
        self.enterContext(patch("elo_bot.extensions.player.mention_user", new=lambda _member, user: f"<@{user}>"))

    async def asyncTearDown(self) -> None:
        await self.client.drop_database(self.database.name)
        await self.client.close()

    async def click(self, callback, custom_id: str, values=()):
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=custom_id, values=list(values), message=None,
                        send=AsyncMock(), edit_origin=AsyncMock())
        ctx.author.id = int(OWNER)
        ctx.author.has_role.return_value = True
        ctx.guild = MagicMock()
        ctx = private_reply_context(ctx)
        await callback.callback.func(self.cog, ctx)
        return ctx

    async def stored(self) -> dict:
        self.assertIsNotNone(await Player.find_one(Player.user_id == OWNER))
        return await Player.get_pymongo_collection().find_one({"_id": OWNER})

    async def test_toggles_treat_a_missing_field_as_on(self):
        for prefix, field in (("challenges", "challenge"), ("capital_peak", "capital_peak_enabled")):
            with self.subTest(field):
                callback = getattr(self.cog, f"settings_{prefix}")
                await self.click(callback, f"settings|{prefix}|{OWNER}|off|0")
                self.assertIs((await self.stored())[field], False)
                stale = await self.click(callback, f"settings|{prefix}|{OWNER}|off|0")
                self.assertIs((await self.stored())[field], False)
                self.assertEqual(private_reply(stale), f"{IMPORTANT_EMOJI} This changed since the panel opened.")

    async def test_blocking_on_a_player_without_a_blocked_list(self):
        await self.click(self.cog.settings_blocked, f"settings|blocked|{OWNER}|0|{blocked_version(0, [])}",
                         [MagicMock(id=222)])
        self.assertEqual((await self.stored())["blocked_users"], ["222"])

        version = blocked_version(0, ["222"])
        await self.click(self.cog.settings_blocked, f"settings|blocked|{OWNER}|0|{version}",
                         [MagicMock(id=222), MagicMock(id=333)])
        self.assertEqual((await self.stored())["blocked_users"], ["222", "333"])

        version = blocked_version(0, ["222", "333"])
        await self.click(self.cog.settings_blocked, f"settings|blocked|{OWNER}|0|{version}")
        self.assertEqual((await self.stored())["blocked_users"], [])
