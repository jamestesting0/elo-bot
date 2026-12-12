import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.extensions.base import BaseCommands
from elo_bot.config.presentation import LB_ENTRIES_PER_PAGE
from elo_bot.extensions.base import leaderboard
from elo_bot.features.bases.layouts.queries import BaseLeaderboardRow
from elo_bot.features.bases.layouts.ui import _parse_base_lb_title
from tests._contexts import track_acknowledgement
from tests._patch_sites import patch_sites


class TestBaseLeaderboardPagination(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.ext = {}
        self.cog = BaseCommands(self.bot)

    async def test_page_button_opens_modal(self):
        # Given: the base-leaderboard owner clicks its current/total control
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user.id = 123
        ctx.send = AsyncMock()
        ctx.send_modal = AsyncMock()

        # When: the base-leaderboard page callback handles the click
        await self.cog.base_lb_page_button.callback(ctx)

        # Then: it opens only the base-leaderboard modal
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual(modal.custom_id, "base_lb_page_modal")
        self.assertEqual(modal.components[0].custom_id, "page")
        ctx.send.assert_not_awaited()

    async def test_empty_leaderboard_disables_page_controls(self):
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        with patch.object(leaderboard, "BaseLayout"), patch.object(
            leaderboard, "sort_bases", new=AsyncMock(return_value=[]),
        ):
            await self.cog.base_leaderboard.callback.func(self.cog, ctx, "Barbarian Camp")

        payload = ctx.send.await_args.kwargs
        self.assertEqual(payload["embed"].description, "Not enough data.")
        buttons = payload["components"][-1].components
        self.assertEqual(buttons[1].label, "1/1")
        self.assertTrue(all(button.disabled for button in buttons))

    async def test_stale_next_button_shows_last_available_page(self):
        ctx = MagicMock(spec=ipy.ComponentContext, edit_origin=AsyncMock())
        ctx.author.id = ctx.message.interaction.user.id = 123
        ctx.custom_id = f"base_lb_right|{LB_ENTRIES_PER_PAGE}"
        ctx.message.embeds = [ipy.Embed(title="**Best Performing Barbarian Camp Bases (Excellent)**")]
        ctx.message.components = [MagicMock(), MagicMock(), MagicMock()]
        remaining = BaseLeaderboardRow(records=[["attacker", 1, 60]] * 6)
        with patch.object(leaderboard, "BaseLayout"), patch.object(
            leaderboard, "sort_bases", new=AsyncMock(return_value=[remaining]),
        ):
            await self.cog.base_lb_right_button.callback.func(self.cog, ctx)

        payload = ctx.edit_origin.await_args.kwargs
        self.assertIn("1.00⭐ 60.00%", payload["embeds"][0].description)
        left, page, right = payload["components"][-1].components
        self.assertEqual(page.label, "1/1")
        self.assertTrue(left.disabled)
        self.assertTrue(right.disabled)

    @patch('elo_bot.extensions.base.leaderboard.construct_base_leaderboard_string', new_callable=AsyncMock)
    @patch('elo_bot.extensions.base.leaderboard.sort_bases', new_callable=AsyncMock)
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_page_modal_jumps_and_preserves_selects(
            self, mock_base_layout, mock_sort_bases, mock_construct_leaderboard):
        # Given: eleven freshly sorted bases and two existing filter rows
        bases = [MagicMock() for _ in range(LB_ENTRIES_PER_PAGE + 1)]
        mock_sort_bases.return_value = bases
        mock_construct_leaderboard.return_value = "last base"
        district_row = MagicMock()
        quality_row = MagicMock()
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.author.id = 123
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [SimpleNamespace(
            title="**Best Barbarian Camp Bases (Excellent)**",
            description="first page",
        )]
        ctx.message.components = [district_row, quality_row, MagicMock()]
        ctx.message.edit = AsyncMock()
        ctx.edit = AsyncMock()
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # When: the owner submits the final page number
        await self.cog.base_lb_page_modal.callback(ctx, page="2")

        self.assertEqual(mock_construct_leaderboard.await_args.args[1:], (bases, LB_ENTRIES_PER_PAGE))
        self.assertEqual(ctx.edit.await_args.args, ("@original",))
        rows = ctx.edit.await_args.kwargs["components"]
        self.assertEqual([o.value for row in rows[:-1] for o in row.components[0].options if o.default],
                         ["Barbarian Camp", "Excellent", "Hitrate"])
        page_button = rows[-1].components[1]
        self.assertEqual(page_button.label, "2/2")
        self.assertEqual(page_button.custom_id, "base_lb_page")
        self.assertFalse(page_button.disabled)
        self.assertTrue(rows[-1].components[2].disabled)
        ctx.edit.assert_awaited_once()
        ctx.message.edit.assert_not_awaited()
        ctx.defer.assert_awaited_once_with(edit_origin=True)
        ctx.send.assert_not_awaited()

    @patch('elo_bot.extensions.base.leaderboard.sort_bases', new_callable=AsyncMock)
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_page_modal_rejects_stale_page(self, mock_base_layout, mock_sort_bases):
        # Given: a modal opened for page two after the dataset shrank to one page
        mock_sort_bases.return_value = [MagicMock()]
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.author.id = 123
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [SimpleNamespace(
            title="**Best Barbarian Camp Bases (Excellent)**",
            description="unchanged",
        )]
        ctx.message.components = [MagicMock(), MagicMock(), MagicMock()]
        ctx.message.edit = AsyncMock()
        ctx.edit = AsyncMock()
        ctx.send = AsyncMock()
        ctx.client, ctx.token = MagicMock(), "token"
        ctx.client.http.post_followup = AsyncMock()
        track_acknowledgement(ctx)

        # When: the owner submits the stale page number
        await self.cog.base_lb_page_modal.callback(ctx, page="2")

        # Then: the fresh one-page bound is reported privately without editing
        reply = ctx.client.http.post_followup.await_args.args[0]
        self.assertIn("between 1 and 1", reply["content"])
        self.assertEqual(reply["flags"], ipy.MessageFlags.EPHEMERAL)
        ctx.send.assert_not_awaited()
        ctx.edit.assert_not_awaited()
        ctx.message.edit.assert_not_awaited()

    def test_title_parser_reads_the_short_and_the_old_title(self):
        for title in ("**Best Barbarian Camp Bases (Excellent)**", "**Best Performing Barbarian Camp Bases (Excellent)**"):
            with self.subTest(title=title):
                self.assertEqual(_parse_base_lb_title(title), ("Barbarian Camp", "Excellent"))

    async def test_select_with_no_bases_shows_the_empty_board_and_marks_the_choice(self):
        # A select that keeps the old board would show a district the board is not for. This board was posted
        # before the title was shortened, so the quality is read from the old form.
        ctx = MagicMock(spec=ipy.ComponentContext, edit_origin=AsyncMock(), send=AsyncMock(), defer=AsyncMock())
        ctx.author.id = ctx.message.interaction.user.id = 123
        ctx.message.embeds = [ipy.Embed(title="**Best Performing Barbarian Camp Bases (Excellent)**",
                                        description="old board")]
        ctx.values = ["Goblin Mines"]
        with patch.object(leaderboard, "BaseLayout"), patch.object(
            leaderboard, "sort_bases", new=AsyncMock(return_value=[]),
        ):
            await self.cog.district_type_select.callback.func(self.cog, ctx)

        payload = ctx.edit_origin.await_args.kwargs
        self.assertEqual(payload["embeds"][0].title, "**Best Goblin Mines Bases (Excellent) · Hitrate**")
        self.assertEqual(payload["embeds"][0].description, "Not enough data.")
        district, quality = (row.components[0] for row in payload["components"][:2])
        self.assertEqual([option.value for option in district.options if option.default], ["Goblin Mines"])
        self.assertEqual([option.value for option in quality.options if option.default], ["Excellent"])
        ctx.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
