from unittest.mock import MagicMock, AsyncMock, patch
import interactions as ipy
from elo_bot.db import BaseLink, Match, OverrideCode
from elo_bot.config.ids import BOT_ID
from elo_bot.config.presentation import UNAVAILABLE_IMAGE
from tests._patch_sites import patch_sites
from tests._match_commands_case import MatchCommandsCase


class TestMatchCommands(MatchCommandsCase):
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_match_base_remove_success(self, mock_match):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 123
        ctx.author.has_any_role.return_value = True
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # Mock match
        mock_match_doc = MagicMock(spec=Match)
        mock_base_obj = MagicMock()
        mock_base_obj.link = "http://link"
        mock_match_doc.participants = [
            MagicMock(user_id="123", bases=[mock_base_obj, None, None], base_store=None, opponent_bases_stored=False),
            MagicMock(user_id="456", bases=[None, None, None], base_store=None, opponent_bases_stored=False)
        ]
        mock_match_doc.id = "MATCH"
        mock_match_doc.host_clans = [None, None]
        write = mock_match_doc.get_pymongo_collection.return_value.update_one = AsyncMock(
            return_value=MagicMock(matched_count=1))
        mock_match_doc.is_war = True
        mock_match_doc.is_autowin = False
        mock_match_doc.hosts = [None, None]
        mock_match_doc.times = [None, None]
        mock_match_doc.final_districts = ["Barbarian Camp"]
        mock_match.find_one = AsyncMock(return_value=mock_match_doc)

        # Execute: a player removes their own base.
        await self.cog.match_base_remove.callback(ctx, district="Barbarian Camp")

        # Verify: only the removed district is written, and only while the bases are unstored and not started on.
        query, update = write.await_args.args
        self.assertEqual(update, {"$set": {"participants.0.bases.0": None}})
        self.assertEqual(query["participants.1.base_store"], {"$not": {"$type": "object"}})
        self.assertEqual(query["participants.1.opponent_bases_stored"], {"$ne": True})
        self.assertIsNone(mock_match_doc.participants[0].bases[0])
        ctx.send.assert_called()
        self.assertIn("removed", ctx.send.call_args[0][0])

    async def test_host_and_player_base_links_are_parsed_before_the_match_is_read(self):
        # /match base set indexed link.split("%")[1] and raised IndexError on a link without "%".
        link = "https://link.clashofclans.com/?action=OpenLayout&id=TH15"
        with patch("elo_bot.extensions.match.bases.Match") as match_model:
            match_model.find_one = AsyncMock()
            for name, invoke in (
                ("set", lambda ctx: self.cog.match_base_set.callback(ctx, player=0, base_link=link, base_ss=None)),
                ("submit", lambda ctx: self.cog.match_base_submit.callback(ctx, base_link=link, base_ss=None)),
            ):
                with self.subTest(command=name):
                    ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
                    await invoke(ctx)
                    self.assertIn("does not look like", ctx.send.await_args.args[0])
            match_model.find_one.assert_not_awaited()

    @patch('elo_bot.extensions.match.bases.validators')
    @patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_match_base_set_success(self, mock_match, mock_base_layout, mock_validators):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.has_any_role.return_value = True
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.channel.id = 999

        mock_validators.url.return_value = True
        mock_base_layout.find_one = AsyncMock(return_value=None) # No existing base

        # Mock Match
        mock_match_doc = MagicMock()
        mock_match_doc.participants = [MagicMock(user_id="111", bases=[None]), MagicMock(user_id="222", bases=[None])]
        mock_match_doc.hosts = [str(ctx.author.id)]
        mock_match_doc.final_districts = ["Barbarian Camp"]
        write = mock_match_doc.get_pymongo_collection.return_value.update_one = AsyncMock(
            return_value=MagicMock(matched_count=1))
        mock_match.find_one = AsyncMock(return_value=mock_match_doc)

        # Execute
        # Link must be valid per code logic
        # 3A1 is Barbarian Camp, encoded as %3A1 in the ID part (because split('%')[2] gets 3A1)
        await self.cog.match_base_set.callback(ctx, player=123, base_link="https://link.clashofclans.com/?action=OpenLayout&id=TH15%3ACC%3A1%3AAAAAA", base_ss=None)

        # Verify
        write.assert_awaited_once()
        self.assertIn("participants.1.bases.0", write.await_args.args[1]["$set"])
        ctx.send.assert_called()
        self.assertIn("set", ctx.send.call_args[0][0])

    @patch('elo_bot.extensions.match.bases.validators')
    @patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_match_base_submit_success(self, mock_match, mock_base_layout, mock_validators):
        for scheduled_time in (3000000000, None):
            with self.subTest(scheduled_time=scheduled_time):
                ctx = MagicMock(spec=ipy.SlashContext)
                ctx.author.id = 123
                ctx.author.has_any_role.return_value = True
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock()
                ctx.channel.id = 999
                ctx.channel.fetch_pinned_messages = AsyncMock(return_value=[])
                mock_msg = MagicMock(
                    pin=AsyncMock(), edit=AsyncMock(),
                    embeds=[MagicMock(fields=[MagicMock() for _ in range(4)] + [MagicMock(value="")])],
                )
                mock_msg.author.id = BOT_ID
                mock_msg.components = [ipy.ActionRow(ipy.Button(
                    style=ipy.ButtonStyle.GRAY, label="Submit Result", custom_id="submit_button|TOKEN",
                ))]
                ctx.channel.history.return_value.__aiter__.return_value = [mock_msg]
                mock_validators.url.return_value = True
                mock_base_layout.find_one = AsyncMock(return_value=None)
                mock_match_doc = MagicMock(
                    token="TOKEN", thread_message_id=None,
                    participants=[MagicMock(user_id="123", bases=[None]), MagicMock(user_id="456", bases=[None])],
                    times=[scheduled_time, scheduled_time], is_war=False,
                    matched_time=3000000000, final_districts=["Barbarian Camp"],
                )
                write = mock_match_doc.get_pymongo_collection.return_value.update_one = AsyncMock(
                    return_value=MagicMock(matched_count=1))
                mock_match.find_one = AsyncMock(return_value=mock_match_doc)

                await self.cog.match_base_submit.callback(
                    ctx,
                    base_link="https://link.clashofclans.com/?action=OpenLayout&id=TH15%3ACC%3A1%3AAAAAA",
                    base_ss=None,
                )

                write.assert_awaited_once()
                self.assertIn("participants.0.bases.0", write.await_args.args[1]["$set"])
                self.assertIn("submitted", ctx.send.await_args.args[0])

    @patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_match_base_view_hides_own_helper_images_and_links_in_both_formats(self, mock_match, mock_base_layout):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.channel.id = 999

        # Mock Match
        image = "https://example.com/layout.png"
        assigned = BaseLink(link="https://example.com/assigned", image="https://example.com/helper.webp",
                            base_quality="Excellent", scout_view=True)
        previous = BaseLink(link="https://example.com/previous", image="https://example.com/old.png")
        submitted = BaseLink(link="https://example.com/submitted", image=image)
        match_doc = MagicMock(is_war=False, hosts=[None, None])
        match_doc.participants = [
            MagicMock(user_id="123", bases=[assigned, previous, submitted]),
            MagicMock(user_id="456", bases=[BaseLink(link="https://example.com/opponent", image=image)]),
        ]
        match_doc.final_districts = ["Barbarian Camp", "Builder's Workshop", "Dragon Cliffs"]
        mock_match.find_one = AsyncMock(return_value=match_doc)

        renewed = MagicMock(link="https://example.com/current", previous_links=[previous.link])
        mock_base_layout.find.return_value.to_list = AsyncMock(return_value=[renewed])

        for match_format in ("ordinary_three", "elo_final_seven"):
            with self.subTest(match_format=match_format):
                match_doc.format = match_format
                await self.cog.match_base_view.callback.func(self.cog, ctx, player=1)
                response = ctx.send.await_args.kwargs
                self.assertTrue(response["ephemeral"])
                assigned_embed, previous_embed, submitted_embed = response["embeds"]
                for embed, base in ((assigned_embed, assigned), (previous_embed, previous)):
                    self.assertEqual(embed.image.url, UNAVAILABLE_IMAGE)
                    self.assertNotIn(base.link, embed.description)
                    self.assertNotIn(base.image, str(embed.to_dict()))
                self.assertEqual(submitted_embed.image.url, image)
                self.assertEqual(submitted_embed.description, f"[Base Link]({submitted.link})")

    @patch.object(OverrideCode, "is_valid", new_callable=AsyncMock)
    @patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_match_base_remove_all_checks_the_opponents_result(
            self, mock_match, mock_base_layout, mock_is_valid):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 111
        ctx.channel.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        own_base = MagicMock(link="https://example.com/base")
        match = MagicMock(spec=Match)
        match.is_autowin = False
        match.is_war = True
        match.hosts = [None, None]
        match.times = [None, None]
        match.final_districts = ["Barbarian Camp", "Skeleton Park", "Dragon Cliffs"]
        match.participants = [
            MagicMock(user_id="111", result=[None, None, None], bases=[own_base, None, None], base_store=None,
                      opponent_bases_stored=False),
            MagicMock(user_id="222", result=["3.100", "2.90", "2.80"], bases=[None, None, None], base_store=None,
                      opponent_bases_stored=False),
        ]
        match.save_changes = AsyncMock()
        mock_match.find_one = AsyncMock(return_value=match)
        mock_base_layout.find_one = AsyncMock(return_value=None)
        mock_is_valid.return_value = False

        await self.cog.match_base_remove.callback(ctx)

        self.assertIs(match.participants[0].bases[0], own_base)
        match.get_pymongo_collection.assert_not_called()
        self.assertIn("finished", ctx.send.call_args[0][0].lower())
