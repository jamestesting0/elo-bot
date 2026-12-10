import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie.odm.fields import ExpressionField

from elo_bot.extensions.base import BaseCommands
from elo_bot.config.emojis import IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import BASE_RENEWAL_LOGS_CHANNEL
from elo_bot.discord.embeds import embed_color
from elo_bot.features.base_submission.parsing import parse_base_district
from tests._contexts import track_acknowledgement
from tests._patch_sites import patch_sites


BASE_RENEW_MODAL_CALLBACK = BaseCommands.base_renew_modal.callback


class TestBaseRenewalCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.ext = {}
        self.renewal_logs_channel = MagicMock()
        self.renewal_logs_channel.send = AsyncMock()
        self.bot.fetch_channel = AsyncMock(return_value=self.renewal_logs_channel)
        self.cog = object.__new__(BaseCommands)
        BaseCommands.__init__(self.cog, self.bot)

    def test_renewal_commands_use_requested_paths(self) -> None:
        # Given
        command_paths = {
            command.resolved_name
            for klass in BaseCommands.__mro__[:BaseCommands.__mro__.index(ipy.Extension)]
            for command in vars(klass).values()
            if isinstance(command, ipy.SlashCommand)
        }

        # When
        renew_command = BaseCommands.base_renew

        # Then
        self.assertEqual(renew_command.resolved_name, "base renew")
        self.assertEqual([str(option.name) for option in renew_command.options], ["base_link", "new_base_link"])
        self.assertNotIn("base set link", command_paths)
        self.assertNotIn("base autorenew", command_paths)

    @patch('elo_bot.extensions.base.manage.utils.misc_utils.disable_components', return_value=[])
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_renewal_modal_logs_success(self, mock_base_layout, _mock_disable_components) -> None:
        # Given
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        new_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ABBBBB"
        base = self.stored_base(old_link, matched=1)
        mock_base_layout.link = ExpressionField("link")
        mock_base_layout.find_one = AsyncMock(return_value=base)
        ctx = self.renewal_context(f"[Base Link]({old_link})")

        # When
        clock = MagicMock()
        clock.now.return_value.timestamp.return_value = 2_000_000_000
        with patch_sites(('elo_bot.extensions.base.submissions.datetime', 'elo_bot.extensions.base.manage.datetime', 'elo_bot.extensions.base.private.datetime'), clock):
            await BASE_RENEW_MODAL_CALLBACK(self.cog, ctx, renewed_link=new_link)

        # Then
        self.assertEqual(base.link, new_link)
        mock_base_layout.find_one.assert_awaited_once_with({"link": old_link})
        self.assertEqual(base.get_pymongo_collection.return_value.update_one.await_args.args[1], {"$set": {
            "expiration_date": 2_000_000_000 + 15 * 86400, "link": new_link,
        }, "$addToSet": {"previous_links": old_link}})
        self.bot.fetch_channel.assert_awaited_once_with(BASE_RENEWAL_LOGS_CHANNEL)
        self.renewal_logs_channel.send.assert_awaited_once()
        renewal_embed = self.renewal_logs_channel.send.await_args.kwargs["embed"].to_dict()
        self.assertEqual(renewal_embed["title"], "Barbarian Camp Base Renewed")
        self.assertEqual(renewal_embed["description"], f"[Base Link]({new_link})")
        self.assertEqual(renewal_embed["image"]["url"], "https://example.com/base.png")
        self.assertEqual(renewal_embed["color"], embed_color())
        reminder = ctx.edit.await_args.kwargs["embeds"][0]
        self.assertEqual((reminder.fields[-1].name, reminder.fields[-1].value),
                         ("**New Base Link**", f"[Base Link]({new_link})"))
        ctx.client.http.post_followup.assert_not_awaited()

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_renew_with_a_new_link_reports_success_when_the_log_fails(self, mock_base_layout) -> None:
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        new_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ABBBBB"
        base = self.stored_base(old_link, matched=1)
        mock_base_layout.find_one = AsyncMock(return_value=base)
        self.renewal_logs_channel.send.side_effect = ipy.errors.HTTPException(MagicMock(status=403), "Missing Access")
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())

        # The class's callback is bound to whichever cog was created first; call the function on this cog.
        callback = BaseCommands.base_renew.callback
        await getattr(callback, "func", callback)(self.cog, ctx, base_link=old_link, new_base_link=new_link)

        base.get_pymongo_collection.return_value.update_one.assert_awaited_once()
        self.renewal_logs_channel.send.assert_awaited_once()
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} You have successfully renewed a base for `Barbarian Camp`.\n"
            f"{IMPORTANT_EMOJI} Renewed, but the log could not be posted.", ephemeral=True)

    async def test_renewal_modal_rejects_invalid_links_before_accessing_the_base(self) -> None:
        valid_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        prefix = valid_link.split("%")[0]
        for old_link, new_link, expected in (
            (valid_link, prefix, "does not look like"),
            (valid_link, f"{prefix}%3ACC", "does not look like"),
            (valid_link, f"{prefix}%3ACC%3A1", "does not look like"),
            (valid_link, valid_link.replace(".com", ".com.example"), "does not look like"),
            (valid_link, f"{prefix}%3ACC%3A99%3ABBBBB", "does not look like"),
            (prefix, valid_link, "original base link is invalid"),
        ):
            with self.subTest(old_link=old_link, new_link=new_link):
                ctx = self.renewal_context(old_link)
                with patch("elo_bot.extensions.base.manage.BaseLayout") as model:
                    model.find_one = AsyncMock()
                    callback = self.cog.base_renew_modal.callback
                    await getattr(callback, "func", callback)(self.cog, ctx, renewed_link=new_link)
                model.find_one.assert_not_awaited()
                ctx.edit.assert_not_awaited()
                reply = ctx.client.http.post_followup.await_args.args[0]
                self.assertIn(expected, reply["content"])
                self.assertEqual(reply["flags"], ipy.MessageFlags.EPHEMERAL)

    def renewal_context(self, old_link: str):
        ctx = MagicMock(spec=ipy.ModalContext, send=AsyncMock(), edit=AsyncMock())
        ctx.message.embeds = [ipy.Embed(description="Expires in 2 days",
                                        fields=[ipy.EmbedField(name="**Old Base Link**", value=old_link)])]
        ctx.message.components = []
        ctx.client, ctx.token = MagicMock(), "token"
        ctx.client.http.post_followup = AsyncMock()
        return track_acknowledgement(ctx)

    def stored_base(self, link: str, matched: int):
        base = MagicMock(district="Barbarian Camp", link=link, expiration_date=1_000, image_url="https://example.com/base.png")
        base.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=matched))
        return base

    async def test_empty_link_extends_the_expiry_and_keeps_the_link(self) -> None:
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        base = self.stored_base(old_link, matched=1)
        ctx = self.renewal_context(old_link)
        with patch("elo_bot.extensions.base.manage.BaseLayout") as model, \
                patch("elo_bot.extensions.base.manage.datetime") as clock:
            model.find_one = AsyncMock(return_value=base)
            clock.now.return_value.timestamp.return_value = 2_000_000_000
            callback = self.cog.base_renew_modal.callback
            await getattr(callback, "func", callback)(self.cog, ctx, renewed_link="  ")

        query, update = base.get_pymongo_collection.return_value.update_one.await_args.args
        self.assertEqual(query["link"], old_link)
        self.assertEqual(update, {"$set": {"expiration_date": 2_000_000_000 + 15 * 86400}})
        reminder = ctx.edit.await_args.kwargs["embeds"][0]
        self.assertEqual(reminder.fields[-1].name, "**Expiry Extended**")
        self.renewal_logs_channel.send.assert_awaited_once()
        ctx.client.http.post_followup.assert_not_awaited()

    async def test_second_renewal_of_the_same_reminder_changes_nothing(self) -> None:
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        new_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ABBBBB"
        # Another staff member renewed this base after this one opened the form.
        base = self.stored_base(old_link, matched=0)
        ctx = self.renewal_context(old_link)
        with patch("elo_bot.extensions.base.manage.BaseLayout") as model:
            model.find_one = AsyncMock(return_value=base)
            callback = self.cog.base_renew_modal.callback
            await getattr(callback, "func", callback)(self.cog, ctx, renewed_link=new_link)

        query = base.get_pymongo_collection.return_value.update_one.await_args.args[0]
        self.assertEqual((query["link"], query["expiration_date"]), (old_link, 1_000))
        ctx.edit.assert_not_awaited()
        self.renewal_logs_channel.send.assert_not_awaited()
        self.assertIn("already renewed", ctx.client.http.post_followup.await_args.args[0]["content"])

    def test_district_parser_accepts_published_link_formats(self) -> None:
        # Layout IDs are URL-safe base64, and the language path segment varies or is absent.
        for link, district in (
            ("https://link.clashofclans.com/en?action=OpenLayout&id=TH16%3ACC%3A0%3AAAAAPQAAAAI_2Lx4-VfZY",
             "Capital Peak"),
            ("https://link.clashofclans.com/de?action=OpenLayout&id=TH15%3ACC%3A8%3AAAAAHAAAAAIfpF", "Goblin Mines"),
            ("https://link.clashofclans.com/?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA", "Barbarian Camp"),
        ):
            with self.subTest(link=link):
                self.assertEqual(parse_base_district(link), district)

    async def test_renew_button_resolves_raw_and_hyperlinked_warning(self) -> None:
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        for displayed_link in (old_link, f"[Base Link]({old_link})"):
            with self.subTest(displayed_link=displayed_link):
                ctx = MagicMock(spec=ipy.ComponentContext)
                ctx.message.embeds = [ipy.Embed(fields=[ipy.EmbedField(name="Base Link", value=displayed_link)])]
                ctx.send_modal = AsyncMock()
                with patch("elo_bot.extensions.base.manage.BaseLayout") as model:
                    model.link = ExpressionField("link")
                    model.find_one = AsyncMock(return_value=MagicMock())
                    callback = BaseCommands.base_renew_button.callback
                    await getattr(callback, "func", callback)(self.cog, ctx)
                model.find_one.assert_awaited_once_with({"link": old_link})
                ctx.send_modal.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
