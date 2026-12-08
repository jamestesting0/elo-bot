"""Irreversible staff commands act only on what their confirmation showed, against real MongoDB.

Each test changes the stored state while the prompt is open, as another staff member or the player would, and
inserts legacy-shaped documents through pymongo where the command reads fields older documents lack.
"""
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db import BaseLayout, Player, Season
from elo_bot.extensions.base import BaseCommands
from elo_bot.extensions.player import PlayerCommands
from elo_bot.extensions.season import SeasonCommands
from elo_bot.features.finals.administration import migrate_final_identity
from tests._contexts import answer_prompt
from tests.integration._final_fixture import FinalMongoCase

LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
LEGACY_PLAYER = {"_id": "123", "user_id": "123", "tag": "#OLD", "elo": 1400, "highest_elo": 1500}


def confirmed_after(ctx, change):
    """Confirm the prompt `ctx` opens, after running `change` while it is open."""
    click = answer_prompt(ctx, "confirm")
    answered = ctx.client.wait_for_component.return_value

    async def wait(**_kwargs):
        await change()
        return answered

    ctx.client.wait_for_component = AsyncMock(side_effect=wait)
    return click


class TestStaleConfirmations(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = MagicMock(ext={}, get_ext=MagicMock(return_value=MagicMock(refresh_cache=AsyncMock())))

    async def test_season_reset_refuses_after_another_reset_archived_the_season(self):
        await Player.get_pymongo_collection().insert_one(dict(LEGACY_PLAYER))
        await Season(season_number=1, start=1, end=2, players=[]).insert()
        cog = SeasonCommands(self.bot)

        async def other_reset():
            await Season(season_number=2, start=2, end=3, players=[]).insert()

        ctx = MagicMock(spec=ipy.SlashContext, id=100)
        click = confirmed_after(ctx, other_reset)
        await cog.season_reset.callback.func(cog, ctx, start_date="3", end_date="4")

        self.assertEqual([season.season_number for season in await Season.find_all().sort("season_number").to_list()],
                         [1, 2])
        self.assertEqual((await Player.get_pymongo_collection().find_one({"_id": "123"}))["elo"], 1400)
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{ERROR_EMOJI} The season was already reset after this confirmation opened. "
                         "Nothing was reset.")

    async def test_deregister_removes_a_legacy_registration(self):
        await Player.get_pymongo_collection().insert_one(dict(LEGACY_PLAYER))
        cog = PlayerCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, id=101)
        click = answer_prompt(ctx, "confirm")
        await cog.player_deregister.callback.func(cog, ctx, player=MagicMock(id=123, mention="<@123>"))

        self.assertIsNone(await Player.get_pymongo_collection().find_one({"_id": "123"}))
        self.assertTrue(click.edit_origin.await_args.kwargs["content"].startswith(str(SUCCESS_EMOJI)))

    async def test_deregister_removes_a_migrated_legacy_registration(self):
        # Account migration moves `user_id` and keeps `_id`, so the two differ afterwards.
        await Player.get_pymongo_collection().insert_one(dict(LEGACY_PLAYER))
        await migrate_final_identity("123", "456", "9")
        cog = PlayerCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, id=104)
        click = answer_prompt(ctx, "confirm")
        await cog.player_deregister.callback.func(cog, ctx, player=MagicMock(id=456, mention="<@456>"))

        self.assertIsNone(await Player.get_pymongo_collection().find_one({"_id": "123"}))
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{SUCCESS_EMOJI} <@456> is deregistered from the system.")

    async def test_deregister_keeps_a_registration_made_while_the_prompt_was_open(self):
        await Player.get_pymongo_collection().insert_one(dict(LEGACY_PLAYER))
        cog = PlayerCommands(self.bot)

        async def reregister():
            players = Player.get_pymongo_collection()
            await players.delete_one({"_id": "123"})
            await players.insert_one({**LEGACY_PLAYER, "tag": "#NEW", "elo": 950, "highest_elo": 950,
                                      "registered_at": 1_700_000_000.0})

        ctx = MagicMock(spec=ipy.SlashContext, id=102)
        click = confirmed_after(ctx, reregister)
        await cog.player_deregister.callback.func(cog, ctx, player=MagicMock(id=123, mention="<@123>"))

        self.assertEqual((await Player.find_one(Player.user_id == "123")).tag, "#NEW")
        self.assertTrue(click.edit_origin.await_args.kwargs["content"].startswith(str(ERROR_EMOJI)))

    async def test_base_remove_refuses_when_the_base_was_relinked_or_renewed(self):
        layouts = BaseLayout.get_pymongo_collection()
        changes = {"relinked": {"link": LINK + "B"}, "renewed in place": {"expiration_date": 2_000_000_000.0}}
        cog = BaseCommands(self.bot)
        for case, change in changes.items():
            with self.subTest(case):
                await layouts.delete_many({})
                stored = await layouts.insert_one({"district": "Barbarian Camp", "link": LINK, "image_url": "x",
                                                   "records": [], "expiration_date": 1, "quality": "Good"})

                async def renew(change=change, stored=stored):
                    await layouts.update_one({"_id": stored.inserted_id}, {"$set": change})

                ctx = MagicMock(spec=ipy.SlashContext, id=103, defer=AsyncMock())
                click = confirmed_after(ctx, renew)
                await cog.base_remove.callback.func(cog, ctx, base_link=LINK)

                self.assertIsNotNone(await layouts.find_one({"_id": stored.inserted_id}))
                self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                                 f"{ERROR_EMOJI} This base changed after the confirmation opened. Nothing was removed.")
