import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from interactions.models.discord.message import MessageInteraction, MessageInteractionMetadata
from pymongo.errors import AutoReconnect

from elo_bot.app import events
from elo_bot.config.ids import RAID_CHANNEL
from elo_bot.extensions.raid import RaidCommands


class TestRaidPostCleanup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = SimpleNamespace(id=111)
        self.bot = MagicMock(
            ext={}, user=SimpleNamespace(id=123), get_user=MagicMock(return_value=self.owner),
            fetch_channel=AsyncMock(),
        )
        self.report = self.enterContext(patch.object(events, "report_unexpected_error", new=AsyncMock()))
        self.clear_slots = self.enterContext(patch.object(events, "clear_all_base_store_slots", new=AsyncMock()))
        self.enterContext(patch.object(events.runtime, "bot", self.bot, create=True))

    def post(self, *, sender=123, modern=False, name="open-raid-post", matching_embed=True):
        embed = ipy.Embed(title="Raid post")
        if matching_embed:
            embed.set_footer("Report any scammers via support tickets.")
            for name_of_field in ("**CH Level**", "**Capital Trophies**", "**Available Slots**", "**Join Method**"):
                embed.add_field(name=name_of_field, value="1")
        params = dict(id=112, client=self.bot, user_id=111, type=ipy.InteractionType.APPLICATION_COMMAND)
        return SimpleNamespace(author=SimpleNamespace(id=sender), embeds=[embed], delete=AsyncMock(),
                               interaction=None if modern else MessageInteraction(name=name, **params),
                               interaction_metadata=MessageInteractionMetadata(**params) if modern else None)

    async def test_weekend_cleanup_only_deletes_our_raid_posts_and_continues_after_failure(self):
        failed, legacy, modern = self.post(), self.post(), self.post(modern=True)
        other_bot, other_command, other_embed = (
            self.post(sender=555), self.post(name="help"), self.post(modern=True, matching_embed=False),
        )
        failed.delete.side_effect = ipy.errors.Forbidden(SimpleNamespace(status=403, reason="Missing permission"))
        self.clear_slots.side_effect = AutoReconnect("temporary reservation database error")
        self.bot.fetch_channel.return_value = SimpleNamespace(fetch_messages=AsyncMock(return_value=[
            failed, other_bot, other_command, other_embed, legacy, modern,
        ]))

        await events.on_raid_weekend_end()

        for post in (failed, legacy, modern):
            post.delete.assert_awaited_once()
        for post in (other_bot, other_command, other_embed):
            post.delete.assert_not_awaited()
        self.assertEqual(self.report.await_count, 2)

    async def test_weekend_cleanup_ignores_other_bots_and_non_raid_commands(self):
        own, modern, other_bot, unrelated = (
            self.post(), self.post(modern=True), self.post(sender=555), self.post(name="help"),
        )
        self.bot.fetch_channel.return_value = SimpleNamespace(
            fetch_messages=AsyncMock(return_value=[own, modern, other_bot, unrelated]),
        )
        await events.on_raid_weekend_end()
        for post in (own, modern):
            post.delete.assert_awaited_once()
        for post in (other_bot, unrelated):
            post.delete.assert_not_awaited()
        self.report.assert_not_awaited()

    async def test_delete_post_uses_real_interaction_owner_for_modern_metadata(self):
        cog = RaidCommands(self.bot)
        for author in (self.owner, SimpleNamespace(id=222)):
            with self.subTest(author=author.id):
                post = self.post(modern=True)
                ctx = SimpleNamespace(
                    channel=SimpleNamespace(id=RAID_CHANNEL), author=author, target=post,
                    send=AsyncMock(), respond=AsyncMock(),
                )
                await cog.delete_post_message_command.callback.func(cog, ctx)
                self.assertEqual(post.delete.await_count, int(author == self.owner))
                if author != self.owner:
                    ctx.respond.assert_awaited_once()
                    self.assertIn("not the author", ctx.respond.await_args.args[0])
