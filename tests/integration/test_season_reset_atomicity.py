from unittest.mock import AsyncMock, MagicMock

import interactions as ipy
from pymongo.errors import OperationFailure

from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.db import Player, Season
from elo_bot.extensions.season import SeasonCommands
from tests._contexts import answer_prompt
from tests.integration._final_fixture import FinalMongoCase


class TestSeasonResetAtomicity(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for user in ("111", "222"):
            await Player(id=user, user_id=user, tag=f"#P{user}", elo=1400, highest_elo=1450,
                         district_presets=["Barbarian Camp", None, None]).insert()
        self.leaderboard = MagicMock(refresh_cache=AsyncMock())
        self.embeds = MagicMock()
        self.embeds.information.refresh = AsyncMock(return_value=True)
        extensions = {"LeaderboardCommands": self.leaderboard, "EmbedCommands": self.embeds}
        self.cog = SeasonCommands(MagicMock(ext={}, get_ext=MagicMock(side_effect=extensions.get)))

    @staticmethod
    def interaction(interaction_id: int):
        """A `/season reset` whose prompt is confirmed; the outcome replaces the prompt (`ctx.confirmed`)."""
        ctx = MagicMock(spec=ipy.SlashContext, id=interaction_id)
        ctx.confirmed = answer_prompt(ctx, "confirm")
        return ctx

    async def reset(self, ctx):
        await self.cog.season_reset.callback.func(self.cog, ctx, start_date="<t:1:F>", end_date="2")

    async def assert_state(self, elo: int, *, archived: bool):
        players = await Player.find_all().sort("user_id").to_list()
        self.assertEqual([p.elo for p in players], [elo, elo])
        self.assertEqual([p.highest_elo for p in players], [1450, 1450])
        self.assertEqual([p.district_presets for p in players], [["Barbarian Camp", None, None]] * 2)
        seasons = await Season.find_all().to_list()
        if not archived:
            self.assertEqual(seasons, [])
            return
        self.assertEqual(len(seasons), 1)
        season = seasons[0]
        archive = await Season.get_pymongo_collection().find_one({"_id": season.id})
        self.assertNotIn("districts", archive)
        self.assertEqual((season.season_number, season.start, season.end), (1, 1, 2))
        self.assertEqual({p.player_id: p.elo for p in season.players}, {"111": 1400, "222": 1400})

    async def fail_then_retry(self, command: str, mode: dict):
        ctx = self.interaction(100)
        await self.client.admin.command({
            "configureFailPoint": "failCommand", "mode": mode,
            "data": {"failCommands": [command], "errorCode": 2},
        })
        try:
            with self.assertRaises(OperationFailure) as error:
                await self.reset(ctx)
            self.assertEqual(error.exception.code, 2)
            ctx.confirmed.edit_origin.assert_not_awaited()
            self.leaderboard.refresh_cache.assert_not_awaited()
            self.embeds.information.refresh.assert_not_awaited()
            await self.assert_state(1400, archived=False)
        finally:
            await self.client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})

        retry = self.interaction(101)
        await self.reset(retry)
        await self.assert_state(1340, archived=True)
        self.leaderboard.refresh_cache.assert_awaited_once()
        self.embeds.information.refresh.assert_awaited_once_with(force=True)
        self.assertTrue(retry.confirmed.edit_origin.await_args.kwargs["content"].startswith(str(SUCCESS_EMOJI)))

    async def test_rejected_second_player_write_rolls_back_first(self):
        await self.fail_then_retry("findAndModify", {"skip": 1})

    async def test_rejected_archive_insert_rolls_back_all_ratings(self):
        await self.fail_then_retry("insert", {"times": 1})

    async def test_ambiguous_commit_and_same_interaction_replay_apply_once(self):
        await self.client.admin.command({
            "configureFailPoint": "failCommand", "mode": {"times": 1},
            "data": {"failCommands": ["commitTransaction"], "errorLabels": ["UnknownTransactionCommitResult"],
                     "writeConcernError": {"code": 64, "errmsg": "injected ambiguous commit"}},
        })
        try:
            first = self.interaction(100)
            await self.reset(first)
        finally:
            await self.client.admin.command({"configureFailPoint": "failCommand", "mode": "off"})

        await self.assert_state(1340, archived=True)
        self.leaderboard.refresh_cache.assert_awaited_once()
        self.embeds.information.refresh.assert_awaited_once_with(force=True)
        first.confirmed.edit_origin.assert_awaited_once()
        self.assertTrue(first.confirmed.edit_origin.await_args.kwargs["content"].startswith(str(SUCCESS_EMOJI)))
        await self.reset(self.interaction(100))
        await self.assert_state(1340, archived=True)
