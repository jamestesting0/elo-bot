import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from tests._contexts import answer_prompt, track_acknowledgement
from elo_bot.extensions.helper import HelperCommands, HelperScore
from elo_bot.config.presentation import LB_ENTRIES_PER_PAGE
from elo_bot.config.ids import STAFF_ROLE
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI


class TestHelperPagination(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.ext = {}
        self.cog = HelperCommands(self.bot)

    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_stale_points_arrow_lands_on_remaining_helpers(self, ranked_helpers):
        ranked_helpers.return_value = [HelperScore(user_id="42", score=5)]
        ctx = MagicMock(spec=ipy.ComponentContext, edit_origin=AsyncMock(), send=AsyncMock())
        ctx.author.id = ctx.message.interaction.user.id = 123
        ctx.custom_id = f"helper_lb_right|{LB_ENTRIES_PER_PAGE}"
        ctx.message.embeds = [ipy.Embed(title="**Helper Points Leaderboard**")]
        ctx.guild = MagicMock(fetch_member=AsyncMock(return_value=MagicMock(id=42, display_name="Remaining Helper")))

        await self.cog.helper_lb_arrow.callback.func(self.cog, ctx)

        ctx.edit_origin.assert_awaited_once()
        payload = ctx.edit_origin.await_args.kwargs
        self.assertIn("Remaining Helper", payload["embed"].description)
        self.assertEqual(payload["components"][-1].components[1].label, "1/1")

    @patch("elo_bot.extensions.helper.construct_helper_leaderboard_string", new_callable=AsyncMock)
    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_initial_page_button_is_enabled(self, ranked_helpers, mock_construct_leaderboard):
        # Given: eleven helpers in the initial Points leaderboard
        ranked_helpers.return_value = [HelperScore(user_id=str(index), score=index) for index in range(11)]
        mock_construct_leaderboard.return_value = "helpers"
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.guild = MagicMock()
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # When: the helper leaderboard is rendered
        await self.cog.helper_leaderboard.callback(ctx, lb_type="Points", hidden=False)

        # Then: its 1/2 middle control is a clickable helper page button
        select, pagination = ctx.send.await_args.kwargs["components"]
        self.assertEqual([option.label for option in select.components[0].options if option.default], ["Helper Points"])
        page_button = pagination.components[1]
        self.assertEqual(page_button.label, "1/2")
        self.assertEqual(page_button.custom_id, "helper_lb_page")
        self.assertFalse(page_button.disabled)

    @patch("elo_bot.extensions.helper.construct_helper_leaderboard_string", new_callable=AsyncMock)
    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_right_navigation_keeps_enabled_page_button(self, ranked_helpers, mock_construct_leaderboard):
        # Given: eleven helpers and an owner navigating to the second page
        ranked_helpers.return_value = [HelperScore(user_id=str(index), score=index) for index in range(11)]
        mock_construct_leaderboard.return_value = "last helper"
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.guild = MagicMock()
        ctx.custom_id = f"helper_lb_right|{LB_ENTRIES_PER_PAGE}"
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [SimpleNamespace(title="**Helper Points Leaderboard**", description="first")]
        ctx.message.components = [MagicMock()]
        ctx.edit_origin = AsyncMock()
        ctx.send = AsyncMock()

        # When: the right-arrow callback renders the last page
        await self.cog.helper_lb_arrow.callback.func(self.cog, ctx)

        # Then: the updated middle control stays enabled at 2/2
        page_button = ctx.edit_origin.await_args.kwargs["components"][-1].components[1]
        self.assertEqual(page_button.label, "2/2")
        self.assertEqual(page_button.custom_id, "helper_lb_page")
        self.assertFalse(page_button.disabled)

    async def test_page_button_opens_modal(self):
        # Given: the helper-leaderboard owner clicks its current/total control
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user.id = 123
        ctx.send = AsyncMock()
        ctx.send_modal = AsyncMock()

        # When: the helper page callback handles the click
        await self.cog.helper_lb_page_button.callback(ctx)

        # Then: it opens the helper page modal
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual(modal.custom_id, "helper_lb_page_modal")
        self.assertEqual(modal.components[0].custom_id, "page")

    @patch("elo_bot.extensions.helper.construct_helper_leaderboard_string", new_callable=AsyncMock)
    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_page_modal_jumps_to_last_page(self, ranked_helpers, mock_construct_leaderboard):
        # Given: eleven helpers freshly loaded when the modal is submitted
        ranked_helpers.return_value = [HelperScore(user_id=str(index), score=index) for index in range(11)]
        mock_construct_leaderboard.return_value = "last helper"
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.author.id = 123
        ctx.guild = MagicMock()
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [SimpleNamespace(title="**Helper Points Leaderboard**", description="first")]
        ctx.message.components = [MagicMock()]
        ctx.message.edit = AsyncMock()
        ctx.edit = AsyncMock()
        ctx.send = AsyncMock()
        track_acknowledgement(ctx)

        # When: the owner submits page two
        await self.cog.helper_lb_page_modal.callback.func(self.cog, ctx, page="2")

        self.assertEqual(mock_construct_leaderboard.await_args.args[-1], LB_ENTRIES_PER_PAGE)
        pagination = ctx.edit.await_args.kwargs["components"][-1]
        page_button = pagination.components[1]
        self.assertEqual(page_button.label, "2/2")
        self.assertFalse(page_button.disabled)
        self.assertTrue(pagination.components[2].disabled)
        ctx.edit.assert_awaited_once()
        ctx.message.edit.assert_not_awaited()
        ctx.defer.assert_awaited_once_with(edit_origin=True)
        ctx.send.assert_not_awaited()

    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_page_modal_rejects_stale_total(self, ranked_helpers):
        # Given: a page-two modal after only one helper page remains
        ranked_helpers.return_value = [HelperScore(user_id="1", score=1)]
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.author.id = 123
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [SimpleNamespace(title="**Helper Points Leaderboard**", description="unchanged")]
        ctx.message.components = [MagicMock()]
        ctx.message.edit = AsyncMock()
        ctx.edit = AsyncMock()
        ctx.send = AsyncMock()
        ctx.client, ctx.token = MagicMock(), "token"
        ctx.client.http.post_followup = AsyncMock()
        track_acknowledgement(ctx)

        # When: the owner submits the stale page number
        await self.cog.helper_lb_page_modal.callback.func(self.cog, ctx, page="2")

        # Then: fresh bounds reject it privately without editing the leaderboard message
        reply = ctx.client.http.post_followup.await_args.args[0]
        self.assertIn("between 1 and 1", reply["content"])
        self.assertEqual(reply["flags"], ipy.MessageFlags.EPHEMERAL)
        ctx.send.assert_not_awaited()
        ctx.edit.assert_not_awaited()
        ctx.message.edit.assert_not_awaited()

    @patch("elo_bot.extensions.helper.ranked_helpers", new_callable=AsyncMock)
    async def test_owner_can_switch_the_ranking_and_page_through_the_selected_metric(self, ranked_helpers) -> None:
        hosted = [HelperScore(user_id=str(index), score=LB_ENTRIES_PER_PAGE + 1 - index)
                  for index in range(1, LB_ENTRIES_PER_PAGE + 2)]
        ranked_helpers.side_effect = lambda lb_type: hosted if lb_type == "Matches Host" else hosted[::-1]
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.guild.fetch_member = AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, display_name=f"Helper {user}"))
        ctx.message.interaction.user.id = 123
        ctx.message.embeds = [ipy.Embed(title="**Helper Points Leaderboard**")]
        ctx.values = ["Matches Host"]
        ctx.edit_origin = AsyncMock()
        ctx.send = AsyncMock()

        ctx.author.id = 456
        await self.cog.helper_lb_type_select.callback.func(self.cog, ctx)
        ctx.edit_origin.assert_not_awaited()
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

        ctx.author.id = 123
        await self.cog.helper_lb_type_select.callback.func(self.cog, ctx)
        view = ctx.edit_origin.await_args.kwargs
        self.assertEqual(view["embed"].title, "**Helper Matches Hosted Leaderboard**")
        self.assertIn("[Helper 1]", view["embed"].description.splitlines()[0])
        self.assertTrue(view["embed"].description.splitlines()[0].endswith(f"`{LB_ENTRIES_PER_PAGE:.1f}`"))
        self.assertEqual([option.label for option in view["components"][0].components[0].options if option.default],
                         ["Matches Hosted"])
        self.assertEqual(view["components"][-1].components[1].label, "1/2")

        ctx.message.embeds = [view["embed"]]
        ctx.custom_id = view["components"][-1].components[-1].custom_id
        await self.cog.helper_lb_arrow.callback.func(self.cog, ctx)
        next_page = ctx.edit_origin.await_args.kwargs
        self.assertEqual(next_page["embed"].title, view["embed"].title)
        self.assertIn(f"[Helper {LB_ENTRIES_PER_PAGE + 1}]", next_page["embed"].description)
        self.assertEqual(next_page["components"][-1].components[1].label, "2/2")


class TestHelperViews(unittest.IsolatedAsyncioTestCase):
    @patch("elo_bot.extensions.helper.Helper")
    async def test_read_only_views_default_to_caller_or_show_the_selected_helper(self, mock_helper) -> None:
        bot = MagicMock(ext={})
        bot.coc_client.get_player = AsyncMock(return_value=SimpleNamespace(
            town_hall=16, name="Base", tag="#TAG", share_link="https://link.clashofclans.com/", clan=None))
        cog = HelperCommands(bot)
        mock_helper.find_one = AsyncMock(return_value=SimpleNamespace(history=[], points=12, accounts=["#TAG"]))
        caller = MagicMock(spec=ipy.Member, id=123, display_name="James")
        selected = MagicMock(spec=ipy.Member, id=456, display_name="NASA")
        for member in (caller, selected):
            member.has_role.side_effect = lambda role: role == STAFF_ROLE
            member.display_avatar.url = f"https://cdn.discordapp.com/avatars/{member.id}/avatar.png"

        for command, title in ((cog.helper_info, "**Helper Profile**"), (cog.helper_account_view, "**Linked Accounts**")):
            for helper, subject in ((None, caller), (selected, selected)):
                with self.subTest(title=title, user=subject.display_name):
                    ctx = MagicMock(author=caller, defer=AsyncMock(), send=AsyncMock())
                    ctx.guild.fetch_member = AsyncMock()
                    await command.callback.func(cog, ctx, helper=helper)
                    embed = ctx.send.await_args.kwargs["embed"]
                    self.assertEqual(embed.title, title)
                    self.assertEqual((embed.author.name, embed.author.url, embed.author.icon_url),
                                     (subject.display_name, f"https://discord.com/users/{subject.id}",
                                      subject.display_avatar.url))


class TestHelperRemove(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.ext = {}
        self.cog = HelperCommands(self.bot)

    def test_command_only_accepts_selected_user(self):
        option_names = [str(option.name) for option in self.cog.helper_remove.options]

        self.assertEqual(option_names, ["user"])

    @patch("elo_bot.extensions.helper.Helper")
    async def test_plain_user_deletes_helper_without_removing_role(self, mock_helper):
        helper_doc = MagicMock()
        helper_doc.delete = AsyncMock()
        mock_helper.user_id.__eq__.return_value = {"user_id": "123456789012345678"}
        mock_helper.find_one = AsyncMock(return_value=helper_doc)
        ctx = MagicMock(spec=ipy.SlashContext)
        click = answer_prompt(ctx, "confirm")
        user = ipy.User.from_dict(
            {
                "id": "123456789012345678",
                "username": "target",
                "discriminator": "0",
                "avatar": None,
                "global_name": "Target",
                "public_flags": 0,
            },
            self.bot,
        )

        await self.cog.helper_remove.callback(ctx, user=user)

        mock_helper.find_one.assert_awaited_once_with({"user_id": str(user.id)})
        helper_doc.delete.assert_awaited_once_with()
        self.assertEqual(click.edit_origin.await_args.kwargs,
                         {"content": f"{SUCCESS_EMOJI} {user.mention} is removed from the helpers.", "components": []})

    @patch("elo_bot.extensions.helper.Helper")
    async def test_member_with_helper_role_still_has_role_removed(self, mock_helper):
        helper_doc = MagicMock()
        helper_doc.delete = AsyncMock()
        mock_helper.user_id.__eq__.return_value = {"user_id": "123456789012345678"}
        mock_helper.find_one = AsyncMock(return_value=helper_doc)
        ctx = MagicMock(spec=ipy.SlashContext)
        answer_prompt(ctx, "confirm")
        member = MagicMock(spec=ipy.Member)
        member.id = 123456789012345678
        member.mention = "<@123456789012345678>"
        member.roles = [SimpleNamespace(id=STAFF_ROLE)]
        member.remove_role = AsyncMock()

        await self.cog.helper_remove.callback(ctx, user=member)

        member.remove_role.assert_awaited_once_with(STAFF_ROLE)

    @patch("elo_bot.extensions.helper.Helper")
    async def test_failed_role_removal_keeps_the_helper_record(self, mock_helper):
        helper_doc = MagicMock(delete=AsyncMock())
        mock_helper.find_one = AsyncMock(return_value=helper_doc)
        ctx = MagicMock(spec=ipy.SlashContext)
        click = answer_prompt(ctx, "confirm")
        member = MagicMock(spec=ipy.Member, id=123456789012345678, mention="<@123456789012345678>",
                           roles=[SimpleNamespace(id=STAFF_ROLE)])
        member.remove_role = AsyncMock(side_effect=ipy.errors.HTTPException(MagicMock(status=403), "Missing"))

        await self.cog.helper_remove.callback(ctx, user=member)

        helper_doc.delete.assert_not_awaited()
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{ERROR_EMOJI} The helper role could not be removed from <@123456789012345678>. "
                         "Nothing was changed.")

    @patch("elo_bot.extensions.helper.Helper")
    async def test_user_without_helper_record_or_role_is_refused_before_the_prompt(self, mock_helper):
        mock_helper.find_one = AsyncMock(return_value=None)
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.send = AsyncMock()
        member = MagicMock(spec=ipy.Member)
        member.id = 123456789012345678
        member.mention = "<@123456789012345678>"
        member.roles = []
        member.remove_role = AsyncMock()

        await self.cog.helper_remove.callback(ctx, user=member)

        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} <@123456789012345678> is not a helper.", ephemeral=True)
        member.remove_role.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
