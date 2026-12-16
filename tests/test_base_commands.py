import sys
import os
sys.path.append(os.getcwd())

import interactions as ipy
import unittest
from unittest.mock import MagicMock, patch, AsyncMock

from beanie import PydanticObjectId
from elo_bot.features.bases.layouts.queries import BaseExtractionAutocompleteRow
from elo_bot.extensions.base import BaseCommands
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from tests._patch_sites import patch_sites
from tests._contexts import answer_prompt

BASE_RENEW_CALLBACK = BaseCommands.base_renew.callback
LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"


def stored_base(link, matched=1, **fields):
    base = MagicMock(district="Barbarian Camp", link=link, expiration_date=1_000, quality="Good", builder_id=None,
                     image_revision=0, image_url="https://example.com/old.png", fingerprint_extraction=None)
    for name, value in fields.items():
        setattr(base, name, value)
    base.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=matched))
    return base


class TestBaseCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MagicMock(spec=ipy.Client)
        self.bot.owner = MagicMock()
        self.bot.owner.send = AsyncMock()
        self.bot.ext = {}
        self.bot.builder_names = {}
        self.cog = BaseCommands(self.bot)
        self.cog._base_ratings.load = AsyncMock(return_value=MagicMock(ratings={}, tier_means={}))
        matches = self.enterContext(patch("elo_bot.features.bases.layouts.queries.Match"))
        matches.find.return_value.to_list = AsyncMock(return_value=[])

    @patch_sites(('elo_bot.extensions.base.submissions.validators.url', 'elo_bot.extensions.base.manage.validators.url', 'elo_bot.extensions.base.private.validators.url'))
    @patch_sites(('elo_bot.extensions.base.submissions.download_base_screenshot', 'elo_bot.extensions.base.manage.download_base_screenshot', 'elo_bot.extensions.base.private.download_base_screenshot'))
    @patch_sites(('elo_bot.extensions.base.submissions.delete_file', 'elo_bot.extensions.base.manage.delete_file', 'elo_bot.extensions.base.private.delete_file'))
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_add_success(self, mock_base_layout, mock_delete_file, mock_download_screenshot, mock_validate_url):
        # Setup
        mock_validate_url.return_value = True
        mock_download_screenshot.return_value = True

        # Mock BaseLayout.find_one to return None (no existing base)
        mock_base_layout.find_one = AsyncMock(return_value=None)

        # mock BaseLayout.insert()
        mock_instance = MagicMock()
        mock_instance.insert = AsyncMock()
        mock_base_layout.return_value = mock_instance

        # Mock SlashContext
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.author.id = 12345

        # Args
        base_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        base_ss = MagicMock(spec=ipy.Attachment)
        base_ss.url = "httpa://example.com/image.png"
        base_quality = "Excellent"

        # Execute
        await self.cog.base_add.callback.func(self.cog, ctx, base_link, base_ss, base_quality)

        # Verify
        mock_download_screenshot.assert_called_once()
        self.bot.owner.send.assert_called_once()
        mock_delete_file.assert_called_once()
        mock_instance.insert.assert_called_once()
        self.assertTrue(mock_base_layout.call_args.kwargs['normal_helper_onboarding'])
        self.assertEqual(mock_base_layout.call_args.kwargs["elo_seed"].rating, 1054)

        # Check success message
        expected_msg = (f"{SUCCESS_EMOJI} You have successfully added a base for `Barbarian Camp`. "
                        "Fingerprint extraction pending.")
        ctx.send.assert_awaited_once_with(expected_msg, ephemeral=True)

    @patch_sites(('elo_bot.extensions.base.listing.construct_base_embed', 'elo_bot.extensions.base.private.construct_base_embed', 'elo_bot.features.bases.layouts.private.construct_base_embed'))
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_view_opens_a_pasted_link(self, mock_base_layout, mock_construct_embed):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.author.id = 12345
        self.bot.owner.id = 99999

        base_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"

        mock_base = MagicMock()
        mock_base.builder_id = "12345"
        ctx.guild.fetch_member = AsyncMock(return_value=MagicMock(id=12345, display_name="Builder"))
        query = mock_base_layout.find.return_value
        query.clone.return_value.find.return_value.first_or_none = AsyncMock(return_value=mock_base)
        query.clone.return_value.find.return_value.count = AsyncMock(return_value=0)
        query.count = AsyncMock(return_value=1)
        mock_base.id = PydanticObjectId()

        mock_embed = ipy.Embed(title="Base", description=base_link)
        mock_construct_embed.return_value = mock_embed

        # Execute
        await self.cog.base_view.callback.func(self.cog, ctx, base=base_link)

        # Verify
        query.clone.return_value.find.assert_any_call({"link": base_link})
        mock_construct_embed.assert_called_once_with(
            mock_base, "View", names={"12345": "**[Builder](<https://discordapp.com/users/12345>)**"}, rating=None,
        )
        self.assertIn(base_link, ctx.send.await_args.kwargs["components"][0].components[0].content)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    @patch_sites(('elo_bot.extensions.base.submissions.validators.url', 'elo_bot.extensions.base.manage.validators.url', 'elo_bot.extensions.base.private.validators.url'))
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_remove_success(self, mock_base_layout, mock_validate_url):
        # Setup
        mock_validate_url.return_value = True

        ctx = MagicMock(spec=ipy.SlashContext)
        click = answer_prompt(ctx, "confirm")

        base_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"

        mock_base = MagicMock()
        mock_base.district = "Barbarian Camp"
        mock_base.delete = AsyncMock()
        mock_base_layout.find_one = AsyncMock(return_value=mock_base)
        delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
        mock_base_layout.get_pymongo_collection.return_value.delete_one = delete_one

        # Execute
        with patch("elo_bot.extensions.base.manage.clear_base_presets", new=AsyncMock()) as clear_presets:
            await self.cog.base_remove.callback(ctx, base_link)

        # Verify: the base is deleted, then no player keeps it as a preset.
        mock_base_layout.find_one.assert_called_once()
        delete_one.assert_awaited_once_with({"_id": mock_base.id, "link": mock_base.link,
                                             "expiration_date": mock_base.expiration_date})
        clear_presets.assert_awaited_once_with(mock_base)
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{SUCCESS_EMOJI} You have successfully removed a base for `Barbarian Camp`.")

    async def test_base_renew_with_a_new_link_stores_it_and_logs_the_renewal(self):
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        new_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ABBBBB"
        stored = stored_base(old_link)
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        self.cog.send_base_renewal_log = AsyncMock()
        clock = MagicMock()
        clock.now.return_value.timestamp.return_value = 2_000_000_000
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts, \
                patch("elo_bot.extensions.base.manage.datetime", clock):
            layouts.find_one = AsyncMock(return_value=stored)
            await BASE_RENEW_CALLBACK(self.cog, ctx, old_link, f" {new_link} ")

        query, update = stored.get_pymongo_collection.return_value.update_one.await_args.args
        self.assertEqual(query, {"_id": stored.id, "link": old_link, "expiration_date": 1_000})
        self.assertEqual(update, {"$set": {"expiration_date": 2_000_000_000 + 15 * 86400, "link": new_link},
                                  "$addToSet": {"previous_links": old_link}})
        self.assertEqual(stored.link, new_link)
        self.cog.send_base_renewal_log.assert_awaited_once_with(stored)
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} You have successfully renewed a base for `Barbarian Camp`.", ephemeral=True)

    async def test_base_renew_refuses_a_new_link_the_reminder_form_would_refuse(self):
        # `/base set link` stored any URL; the merged command applies the reminder form's checks.
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        cases = {
            "same link": (old_link, "The new link you have entered is the same as the old link."),
            "other district": ("https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A2%3ABBBBB",
                               "Your district of your renewed link is incorrect. The district of the link you "
                               "provided is `Wizard Valley`, but the expected district is `Barbarian Camp`."),
            "not a base link": ("https://example.com/base",
                                "The link you have provided does not look like a Clash of Clans base link."),
        }
        for name, (new_link, reason) in cases.items():
            with self.subTest(name):
                stored = stored_base(old_link)
                ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
                self.cog.send_base_renewal_log = AsyncMock()
                with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
                    layouts.find_one = AsyncMock(return_value=stored)
                    await BASE_RENEW_CALLBACK(self.cog, ctx, old_link, new_link)
                stored.get_pymongo_collection.return_value.update_one.assert_not_awaited()
                self.cog.send_base_renewal_log.assert_not_awaited()
                ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} {reason}", ephemeral=True)

    async def test_base_renew_with_a_new_link_after_another_renewal_changes_nothing(self):
        old_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        new_link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ABBBBB"
        stored = stored_base(old_link, matched=0)
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        self.cog.send_base_renewal_log = AsyncMock()
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.find_one = AsyncMock(return_value=stored)
            await BASE_RENEW_CALLBACK(self.cog, ctx, old_link, new_link)

        self.assertEqual(stored.link, old_link)
        self.cog.send_base_renewal_log.assert_not_awaited()
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} This base was already renewed. Nothing changed.",
                                          ephemeral=True)

    async def test_base_renew_without_a_new_link_asks_helper_to_preserve_it(self):
        ctx = MagicMock(spec=ipy.SlashContext)
        with patch("elo_bot.extensions.base.manage.helper_preserve.autorenew_base", AsyncMock()) as preserve:
            await BASE_RENEW_CALLBACK(self.cog, ctx, "link")
        preserve.assert_awaited_once_with(self.cog, ctx, "link")

    @patch_sites(('elo_bot.extensions.base.listing.construct_base_embed', 'elo_bot.extensions.base.private.construct_base_embed', 'elo_bot.features.bases.layouts.private.construct_base_embed'))
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_list_success(self, mock_base_layout, mock_construct_embed):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.author.has_any_role.return_value = True

        mock_query = MagicMock()
        mock_base_layout.find.return_value = mock_query
        mock_query.find.return_value = mock_query
        mock_query.count = AsyncMock(return_value=1)

        mock_base = MagicMock()
        mock_base.builder_id = "12345"
        ctx.guild.fetch_member = AsyncMock(return_value=MagicMock(id=12345, display_name="Builder"))
        mock_query.sort.return_value.skip.return_value.limit.return_value.to_list = AsyncMock(
            return_value=[mock_base]
        )

        mock_embed = ipy.Embed(title="Base")
        mock_construct_embed.return_value = mock_embed

        # Execute
        await self.cog.base_view.callback.func(
            self.cog, ctx, district="Any", quality="Any", builder=None, hidden=True
        )

        # Verify
        mock_base_layout.find.assert_called()
        mock_construct_embed.assert_called_once_with(
            mock_base, "View", names={"12345": "**[Builder](<https://discordapp.com/users/12345>)**"}, rating=None,
        )
        ctx.send.assert_called_once()

        # Check the combined card, district, quality and sort selects, and pagination.
        call_args = ctx.send.call_args
        self.assertIn("components", call_args.kwargs)
        components = call_args.kwargs["components"]
        self.assertEqual(len(components), 5)
        self.assertIsInstance(components[0], ipy.ContainerComponent)
        self.assertEqual(components[1].components[0].custom_id, "base_list_district_select")
        self.assertEqual(components[2].components[0].custom_id, "base_list_quality_select")
        self.assertEqual(components[3].components[0].custom_id, "base_list_sort_select")
        page_number_button = components[4].components[1]
        self.assertEqual(page_number_button.style, ipy.ButtonStyle.SECONDARY)
        self.assertEqual(page_number_button.label, "1/1")
        self.assertEqual(page_number_button.custom_id, "base_page|Any|Performance|Any|Any|oldest")
        self.assertFalse(page_number_button.disabled)

    @patch_sites(('elo_bot.extensions.base.listing.construct_base_embed', 'elo_bot.extensions.base.private.construct_base_embed', 'elo_bot.features.bases.layouts.private.construct_base_embed'))
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_list_elobot_filters_unknown_builder(self, mock_base_layout, mock_construct_embed):
        # Given: Elo Bot is selected as the builder filter.
        self.bot.user = MagicMock(id=42)
        builder = MagicMock(spec=ipy.User, id=42, mention="<@42>")
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.author.has_any_role.return_value = True
        query = MagicMock()
        mock_base_layout.find.return_value = query
        mock_base_layout.builder_id.__eq__.side_effect = lambda value: ("builder_id", value)
        query.find.return_value = query
        query.count = AsyncMock(return_value=1)
        base = MagicMock()
        base.builder_id = None
        query.sort.return_value.skip.return_value.limit.return_value.to_list = AsyncMock(return_value=[base])
        mock_construct_embed.return_value = ipy.Embed(title="Base")

        # When: the public base list is filtered by Elo Bot.
        await self.cog.base_view.callback.func(
            self.cog,
            ctx,
            district="Any",
            quality="Any",
            builder=builder,
            hidden=True,
        )

        # Then: only unknown-builder bases are queried while pagination retains the bot selection.
        query.find.assert_called_once_with(("builder_id", None))
        components = ctx.send.await_args.kwargs["components"]
        self.assertEqual(components[4].components[1].custom_id, "base_page|Any|Performance|Any|42|oldest")

    async def test_base_edit_writes_every_chosen_field_in_one_update_and_lists_the_changes(self):
        stored = stored_base(LINK, quality="Good", builder_id="7")
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        bot_user = MagicMock(spec=ipy.User, id=99, bot=True)
        clock = MagicMock()
        clock.now.return_value.timestamp.return_value = 2_000_000_000
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts, \
                patch("elo_bot.extensions.base.manage.datetime", clock), \
                patch("elo_bot.features.bases.layouts.placement.time", return_value=2_000_000_000):
            layouts.find_one = AsyncMock(return_value=stored)
            await self.cog.base_edit.callback.func(self.cog, ctx, LINK, quality="Excellent", builder=bot_user,
                                                   expired=True)

        update_one = stored.get_pymongo_collection.return_value.update_one
        update_one.assert_awaited_once_with(
            {"_id": stored.id, "link": LINK, "quality": "Good", "tier_history.0": {"$exists": False}},
            {"$set": {"quality": "Excellent", "builder_id": None, "expiration_date": 2_000_000_000},
             "$push": {"tier_history": {"previous": "Good", "quality": "Excellent", "at": 2_000_000_000}},
             "$unset": {"declined_target": "", "declined_by": "", "declined_at": ""}})
        self.bot.owner.send.assert_not_awaited()
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} The `Barbarian Camp` base was updated.\n"
            "**Quality:** Good → Excellent\n"
            "**Builder:** <@7> → None\n"
            "**Expires:** <t:1000:R> → now", ephemeral=True)

    async def test_base_edit_refuses_invalid_choices_before_reading_the_base(self):
        cases = {
            "no field": ({}, "Choose at least one field to change."),
            "both image options": ({"image_link": "https://example.com/a.png", "recapture_image": True},
                                   "Choose either `image_link` or `recapture_image`, not both."),
            "ephemeral attachment": ({"image_link": "https://cdn.discordapp.com/ephemeral-attachments/1/2/a.png"},
                                     "The attachment link is marked as ephemeral."),
        }
        for name, (options, reply) in cases.items():
            with self.subTest(name):
                ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
                with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
                    layouts.find_one = AsyncMock()
                    await self.cog.base_edit.callback.func(self.cog, ctx, LINK, **options)
                layouts.find_one.assert_not_awaited()
                ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} {reply}", ephemeral=True)

    async def test_base_edit_finds_an_autocompleted_base_by_its_id(self):
        stored = stored_base(LINK)
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.get = AsyncMock(return_value=stored)
            await self.cog.base_edit.callback.func(self.cog, ctx, "0000000000000000000000a1", quality="Great")
        layouts.get.assert_awaited_once_with(PydanticObjectId("0000000000000000000000a1"))
        stored.get_pymongo_collection.return_value.update_one.assert_awaited_once()

    @patch("elo_bot.extensions.base.manage.download_base_screenshot")
    async def test_base_edit_writes_the_new_image_and_fields_together(self, mock_download_screenshot):
        mock_download_screenshot.return_value = True
        uploaded = MagicMock()
        uploaded.attachments = [MagicMock(url="https://cdn.example/durable.webp")]
        self.bot.owner.send.return_value = uploaded
        stored = stored_base(LINK, quality="Good")
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.find_one = AsyncMock(return_value=stored)
            await self.cog.base_edit.callback.func(self.cog, ctx, LINK, quality="Great",
                                                   image_link="https://example.com/image.png")

        update_one = stored.get_pymongo_collection.return_value.update_one
        update_one.assert_awaited_once()
        written = update_one.await_args.args[1]["$set"]
        self.assertEqual(written["quality"], "Great")
        self.assertEqual(update_one.await_args.args[1]["$push"]["tier_history"]["quality"], "Great")
        self.assertEqual(written["image_url"], "https://cdn.example/durable.webp")
        self.assertEqual(written["image_revision"], 1)
        self.assertEqual(written["image_attachment"]["message_id"], str(uploaded.id))
        self.assertEqual(stored.fingerprint_extraction.status, "pending")
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} The `Barbarian Camp` base was updated.\n"
            "**Quality:** Good → Great\n"
            "**Image:** replaced. Fingerprint extraction pending.", ephemeral=True)

    @patch("elo_bot.extensions.base.manage.capture_base_screenshot", new_callable=AsyncMock, return_value=False)
    async def test_base_edit_writes_nothing_when_the_image_step_fails(self, mock_capture):
        stored = stored_base(LINK, quality="Good")
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.find_one = AsyncMock(return_value=stored)
            await self.cog.base_edit.callback.func(self.cog, ctx, LINK, quality="Great", recapture_image=True)

        mock_capture.assert_awaited_once()
        stored.get_pymongo_collection.return_value.update_one.assert_not_awaited()
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} Screenshot unavailable. Nothing was changed.",
                                          ephemeral=True)

    async def test_base_edit_reports_a_base_that_changed_while_the_image_was_uploaded(self):
        uploaded = MagicMock()
        uploaded.attachments = [MagicMock(url="https://cdn.example/durable.webp")]
        self.bot.owner.send.return_value = uploaded
        stored = stored_base(LINK, matched=0)
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts, \
                patch("elo_bot.extensions.base.manage.capture_base_screenshot", AsyncMock(return_value=True)):
            layouts.find_one = AsyncMock(return_value=stored)
            await self.cog.base_edit.callback.func(self.cog, ctx, LINK, quality="Great", recapture_image=True)

        self.assertEqual(stored.quality, "Good")
        self.assertEqual(stored.image_revision, 0)
        ctx.send.assert_awaited_once_with(
            f"{ERROR_EMOJI} Base changed or was deleted; retry with its current screenshot. Nothing was changed.",
            ephemeral=True)

    @patch('elo_bot.extensions.base.leaderboard.construct_base_leaderboard_string')
    @patch('elo_bot.extensions.base.leaderboard.sort_bases')
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    @patch('elo_bot.extensions.base.leaderboard.LB_ENTRIES_PER_PAGE', 5)
    async def test_base_leaderboard_success(self, mock_base_layout, mock_sort_bases, mock_construct_lb_string):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        mock_bases_sorted = [MagicMock() for _ in range(10)]
        mock_sort_bases.return_value = mock_bases_sorted

        mock_construct_lb_string.return_value = "Leaderboard String"

        # Execute
        await self.cog.base_leaderboard.callback(ctx, district="Barbarian Camp", hidden=False)

        # Verify
        mock_base_layout.find.assert_called_once()
        mock_sort_bases.assert_called_once()
        mock_construct_lb_string.assert_called_once()
        ctx.send.assert_called_once()

        # Check components
        call_args = ctx.send.call_args
        self.assertIn("components", call_args.kwargs)
        components = call_args.kwargs["components"]
        self.assertEqual(len(components), 4)
        district_values = {
            option.value for option in components[0].components[0].options
        }
        self.assertTrue({"Wizard Valley", "Capital Peak"}.issubset(district_values))
        self.assertEqual([o.value for o in components[2].components[0].options if o.default], ["Hitrate"])
        page_number_button = components[3].components[1]
        self.assertEqual(page_number_button.label, "1/2")
        self.assertEqual(page_number_button.custom_id, "base_lb_page")
        self.assertFalse(page_number_button.disabled)

    def _autocomplete_ctx(self, *, author_id, input_text="", owner_id=99999, member=None):
        self.bot.owner.id = owner_id
        self.bot.fetch_user = AsyncMock(side_effect=AssertionError("autocomplete must not fetch users"))
        self.bot.get_user = MagicMock(return_value=None)
        ctx = MagicMock(spec=ipy.AutocompleteContext)
        ctx.author.id = author_id
        ctx.input_text = input_text
        ctx.send = AsyncMock()
        ctx.guild.get_member.return_value = member
        return ctx

    @staticmethod
    def _mock_autocomplete_query(mock_base_layout, rows):
        mock_base_layout.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(
            return_value=rows,
        )

    async def _run_base_autocomplete(self, ctx):
        await self.cog.base_autocomplete(ctx)

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_autocomplete_uses_cached_builder_and_sends_once(self, mock_base_layout):
        rows = [
            MagicMock(id=PydanticObjectId("0000000000000000000000a1"), district="Barbarian Camp", builder_id="12345"),
            MagicMock(id=PydanticObjectId("0000000000000000000000b2"), district="Wizard Valley", builder_id="222"),
        ]
        self._mock_autocomplete_query(mock_base_layout, rows)
        member = MagicMock()
        member.__str__.return_value = "@BuilderOne"
        ctx = self._autocomplete_ctx(author_id=12345, member=member)

        await self._run_base_autocomplete(ctx)

        mock_base_layout.find_all.return_value.sort.assert_called_once_with("_id")
        mock_base_layout.find_all.return_value.sort.return_value.project.assert_called_once_with(BaseExtractionAutocompleteRow)
        self.bot.fetch_user.assert_not_called()
        ctx.send.assert_awaited_once_with([
            {"name": "Barbarian Camp by @BuilderOne (0000a1)", "value": "0000000000000000000000a1"},
        ])

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_autocomplete_owner_sees_all_bases_without_fetching_users(self, mock_base_layout):
        rows = [
            MagicMock(id=PydanticObjectId("0000000000000000000000a1"), district="Barbarian Camp", builder_id="111"),
            MagicMock(id=PydanticObjectId("0000000000000000000000b2"), district="Dragon Cliffs", builder_id=None),
        ]
        self._mock_autocomplete_query(mock_base_layout, rows)
        ctx = self._autocomplete_ctx(author_id=99999, owner_id=99999)
        other_builder = MagicMock()
        other_builder.__str__.return_value = "@OtherBuilder"
        self.bot.get_user.side_effect = lambda user_id: other_builder if str(user_id) == "111" else None

        await self._run_base_autocomplete(ctx)

        self.bot.fetch_user.assert_not_called()
        ctx.send.assert_awaited_once_with([
            {"name": "Barbarian Camp by @OtherBuilder (0000a1)", "value": "0000000000000000000000a1"},
            {"name": "Dragon Cliffs by @anonymous (0000b2)", "value": "0000000000000000000000b2"},
        ])

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_autocomplete_matches_input_and_suggests_base_ids(self, mock_base_layout):
        rows = [
            MagicMock(id=PydanticObjectId("0000000000000000000000a1"), district="Barbarian Camp", builder_id="111"),
            MagicMock(id=PydanticObjectId("0000000000000000000000b2"), district="Wizard Valley", builder_id="12345"),
            MagicMock(id=PydanticObjectId("0000000000000000000000c3"), district="Dragon Cliffs", builder_id="12345"),
        ]
        self._mock_autocomplete_query(mock_base_layout, rows)
        member = MagicMock()
        member.__str__.return_value = "@BuilderOne"
        ctx = self._autocomplete_ctx(author_id=12345, input_text="wizard", member=member)

        await self._run_base_autocomplete(ctx)

        ctx.send.assert_awaited_once_with([
            {"name": "Wizard Valley by @BuilderOne (0000b2)", "value": "0000000000000000000000b2"},
        ])

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_autocomplete_uses_builder_name_cache(self, mock_base_layout):
        rows = [MagicMock(id=PydanticObjectId("0000000000000000000000a1"), district="Barbarian Camp", builder_id="12345")]
        self._mock_autocomplete_query(mock_base_layout, rows)
        self.bot.builder_names = {"12345": "@CachedBuilder"}
        ctx = self._autocomplete_ctx(author_id=12345)
        ctx.guild.get_member.return_value = None
        self.bot.get_user.return_value = None

        await self._run_base_autocomplete(ctx)

        self.bot.fetch_user.assert_not_called()
        ctx.send.assert_awaited_once_with([
            {"name": "Barbarian Camp by @CachedBuilder (0000a1)", "value": "0000000000000000000000a1"},
        ])

    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_base_autocomplete_remembers_resolved_builder_names(self, mock_base_layout):
        rows = [MagicMock(district="Barbarian Camp", builder_id="12345")]
        self._mock_autocomplete_query(mock_base_layout, rows)
        member = MagicMock()
        member.tag = "@BuilderOne"
        member.display_name = "Server Nick"
        ctx = self._autocomplete_ctx(author_id=12345, member=member)

        await self._run_base_autocomplete(ctx)

        self.assertEqual(self.bot.builder_names["12345"], "@BuilderOne")

    @patch_sites(('elo_bot.extensions.base.anyio.sleep', 'elo_bot.extensions.base.search.anyio.sleep', 'elo_bot.extensions.base.submissions.anyio.sleep', 'elo_bot.extensions.base.manage.anyio.sleep'), new_callable=AsyncMock)
    @patch_sites(('elo_bot.extensions.base.extraction.BaseLayout', 'elo_bot.extensions.base.submissions.BaseLayout', 'elo_bot.extensions.base.manage.BaseLayout', 'elo_bot.extensions.base.private.BaseLayout', 'elo_bot.extensions.base.leaderboard.BaseLayout', 'elo_bot.features.bases.layouts.queries.BaseLayout', 'elo_bot.features.bases.layouts.ui.BaseLayout', 'elo_bot.features.bases.layouts.private.BaseLayout'))
    async def test_warm_builder_names_fetches_only_missing_users(self, mock_base_layout, mock_sleep):
        rows = [
            MagicMock(district="Barbarian Camp", builder_id="111"),
            MagicMock(district="Wizard Valley", builder_id="222"),
            MagicMock(district="Dragon Cliffs", builder_id="111"),
        ]
        mock_base_layout.find_all.return_value.project.return_value.to_list = AsyncMock(return_value=rows)
        self.bot.builder_names = {"111": "@AlreadyCached"}
        self.bot.get_guild.return_value = None
        self.bot.get_user.return_value = None
        fetched = MagicMock()
        fetched.tag = "@FetchedBuilder"
        fetched.display_name = "Fetched Nick"
        self.bot.fetch_user = AsyncMock(return_value=fetched)

        await self.cog.warm_builder_names()

        self.bot.fetch_user.assert_awaited_once_with("222")
        self.assertEqual(self.bot.builder_names, {"111": "@AlreadyCached", "222": "@FetchedBuilder"})
        mock_sleep.assert_awaited_once_with(0.1)


    async def test_lookup_commands_explain_a_malformed_unknown_link_without_crashing(self):
        # These commands used to index link.split("%")[1] and crashed on a link without "%".
        link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13"
        valid = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        commands = {
            "remove": lambda ctx: self.cog.base_remove.callback(ctx, link),
            "renew with a new link": lambda ctx: BASE_RENEW_CALLBACK(self.cog, ctx, link, valid),
            "edit": lambda ctx: self.cog.base_edit.callback(ctx, link, quality="Good"),
        }
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.find_one = AsyncMock(return_value=None)
            for name, invoke in commands.items():
                with self.subTest(command=name):
                    ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
                    await invoke(ctx)
                    ctx.send.assert_awaited_once()
                    self.assertIn("does not look like", ctx.send.await_args.args[0])

    async def test_stored_base_is_managed_by_exact_link_even_if_the_parser_rejects_it(self):
        # Stored rows predate the strict parser; the bank, not the format check, decides whether one exists.
        legacy = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1"
        stored = MagicMock(district="Barbarian Camp", delete=AsyncMock())
        ctx = MagicMock(spec=ipy.SlashContext)
        click = answer_prompt(ctx, "confirm")
        with patch("elo_bot.extensions.base.manage.BaseLayout") as layouts:
            layouts.find_one = AsyncMock(return_value=stored)
            delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
            layouts.get_pymongo_collection.return_value.delete_one = delete_one
            with patch("elo_bot.extensions.base.manage.clear_base_presets", new=AsyncMock()):
                await self.cog.base_remove.callback(ctx, legacy)
        delete_one.assert_awaited_once_with({"_id": stored.id, "link": stored.link,
                                             "expiration_date": stored.expiration_date})
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{SUCCESS_EMOJI} You have successfully removed a base for `Barbarian Camp`.")


if __name__ == "__main__":
    unittest.main()
