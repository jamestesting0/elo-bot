import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.extensions.self_service import SelfCommands
from elo_bot.config.emojis import ERROR_EMOJI


CALLER_ID = "123456789012345678"


class TestSelfStoreResult(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.match_commands = MagicMock()
        self.match_commands.store_self_result = AsyncMock()
        self.match_commands.store_self_live_result = AsyncMock()
        self.match_commands.store_self_bases = AsyncMock()
        self.bot.get_ext.return_value = self.match_commands
        self.cog = SelfCommands(self.bot)

    @staticmethod
    def make_context(author_id: str = CALLER_ID) -> ipy.SlashContext:
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(id=author_id)
        ctx.channel = MagicMock(id=900)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        return ctx

    @staticmethod
    def make_match() -> SimpleNamespace:
        return SimpleNamespace(
            participants=[
                SimpleNamespace(user_id=CALLER_ID),
                SimpleNamespace(user_id="200"),
            ],
            is_war=True,
            times=[100, 200],
            host_clans=["#FIRST", "#SECOND"],
            final_districts=["Barbarian Camp", "Wizard Valley", "Capital Peak"],
        )

    async def invoke(self, ctx: ipy.SlashContext, match: SimpleNamespace | None) -> MagicMock:
        with patch("elo_bot.extensions.self_service.Match") as match_model:
            match_model.find_one = AsyncMock(return_value=match)
            await self.cog.self_store_result.callback.func(self.cog, ctx)
            return match_model

    async def test_a_match_whose_mode_changed_after_the_first_read_is_refused(self) -> None:
        # The first read chose a private (war) reply; the match the full read returns is live.
        ctx = self.make_context()
        live = self.make_match()
        live.is_war = False
        with patch("elo_bot.extensions.self_service.Match") as match_model:
            match_model.find_one = AsyncMock(side_effect=[SimpleNamespace(is_war=True), live])
            await self.cog.self_store_result.callback.func(self.cog, ctx)

        ctx.defer.assert_awaited_once_with(ephemeral=True)
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} The match changed. Use `/self store result` again.",
                                          ephemeral=True)
        self.match_commands.store_self_result.assert_not_awaited()
        self.match_commands.store_self_live_result.assert_not_awaited()

    def test_registration_has_no_options_and_no_shared_bucket(self) -> None:
        # One decorator bucket would make two war players in one thread wait on each other; the result store's
        # per-side lock (war) and per-match lock (live) serialize what must not overlap.
        command = self.cog.self_store_result
        self.assertEqual(command.resolved_name, "self store result")
        self.assertFalse(command.options)
        self.assertFalse(command.max_concurrency)

    async def test_a_live_match_stores_both_results_publicly(self) -> None:
        # Before the merge a live match needed `/self store result-live`; the match's own mode now decides.
        ctx = self.make_context()
        match = self.make_match()
        match.is_war = False

        await self.invoke(ctx, match)

        ctx.defer.assert_awaited_once_with(ephemeral=False)
        self.match_commands.store_self_live_result.assert_awaited_once_with(ctx, match)
        self.match_commands.store_self_result.assert_not_awaited()
        ctx.send.assert_not_awaited()

    async def test_infers_participant_and_delegates(self) -> None:
        for player, author in ((0, CALLER_ID), (1, "200")):
            with self.subTest(player=player):
                self.bot.reset_mock()
                ctx = self.make_context(author)
                match = self.make_match()

                await self.invoke(ctx, match)

                ctx.defer.assert_awaited_once_with(ephemeral=True)
                self.bot.get_ext.assert_called_once_with("MatchCommands")
                self.match_commands.store_self_result.assert_awaited_once_with(ctx, match, player)
                self.match_commands.store_self_bases.assert_not_awaited()
                ctx.send.assert_not_awaited()

    async def test_rejects_missing_match_and_outsider(self) -> None:
        for author, match in (("300", self.make_match()), (CALLER_ID, None)):
            with self.subTest(author=author, match_present=match is not None):
                self.bot.reset_mock()
                ctx = self.make_context(author)

                await self.invoke(ctx, match)

                ctx.defer.assert_awaited_once_with(ephemeral=True)
                self.bot.get_ext.assert_not_called()
                self.match_commands.store_self_result.assert_not_awaited()
                self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))
                self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_rejects_incomplete_match_configuration(self) -> None:
        cases = {
            "unstarted-side": lambda match: match.times.__setitem__(0, None),
            "missing-host-clan": lambda match: match.host_clans.__setitem__(0, None),
            "missing-district": lambda match: match.final_districts.__setitem__(2, None),
            "wrong-district-count": lambda match: setattr(
                match,
                "final_districts",
                ["Barbarian Camp", "Wizard Valley"],
            ),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                self.bot.reset_mock()
                self.match_commands.store_self_result.reset_mock()
                ctx = self.make_context()
                match = self.make_match()
                mutate(match)

                await self.invoke(ctx, match)

                ctx.defer.assert_awaited_once_with(ephemeral=True)
                self.bot.get_ext.assert_not_called()
                self.match_commands.store_self_result.assert_not_awaited()
                self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))
                self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_reports_missing_match_extension(self) -> None:
        # Given an eligible participant while MatchCommands is unavailable.
        self.bot.get_ext.return_value = None
        ctx = self.make_context()

        # When they invoke self store result.
        await self.invoke(ctx, self.make_match())

        # Then the result leaf reports unavailability without invoking a lifecycle.
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        self.bot.get_ext.assert_called_once_with("MatchCommands")
        self.match_commands.store_self_result.assert_not_awaited()
        self.match_commands.store_self_bases.assert_not_awaited()
        self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])


if __name__ == "__main__":
    unittest.main()
