from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie import init_beanie
from bson import ObjectId
from interactions.models.discord.message import process_message_payload

from elo_bot.config.ids import BOT_ID, INFO_CHANNEL
from elo_bot.db import DiscordMessageRef, EloFinal, Season, ServerState, StickyMessage
from elo_bot.features.embeds.information import InformationPosts
from tests.integration._final_fixture import FinalMongoCase


class TestInformationPosts(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await init_beanie(database=self.database, document_models=[ServerState, StickyMessage])
        await ServerState().insert()
        await Season(season_number=16, start=1, end=int(datetime(2026, 10, 4, tzinfo=UTC).timestamp())).insert()
        self.clock = self.enterContext(patch("elo_bot.features.embeds.information.datetime"))
        self.clock.now.return_value = datetime(2026, 11, 23, 7, tzinfo=UTC)
        self.messages = {}
        self.channel = MagicMock(id=42, send=AsyncMock())
        self.channel.fetch_message = AsyncMock(side_effect=lambda number, **_: self.messages.get(number))
        self.bot = MagicMock(user=SimpleNamespace(id=12), fetch_channel=AsyncMock(return_value=self.channel))
        self.posts = InformationPosts(self.bot)

    def message(self, number, author=12):
        embed = ipy.Embed(title="**Clan Capital Elo System**", description="Old dates\n\n**Hall of Fame**\nWinner")
        embed.set_image(url="https://cdn.example/elo-kings.png")
        message = SimpleNamespace(
            id=number, author=SimpleNamespace(id=author), embeds=[embed], channel=self.channel,
            attachments=[SimpleNamespace(filename="elo-kings.png")],
            components=[ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.GRAY, label="README", custom_id="readme_button"))],
        )

        async def edit(*, embed, **kwargs):
            payload = process_message_payload(embeds=embed, **kwargs)
            self.assertNotIn("components", payload)
            self.assertNotIn("attachments", payload)
            self.assertEqual(payload["embeds"][0]["image"]["url"], "attachment://elo-kings.png")
            message.embeds = [embed]
            return message

        message.edit = AsyncMock(side_effect=edit)
        self.messages[number] = message
        return message

    async def test_updates_regular_and_moved_sticky_in_place_and_skips_unchanged_dates(self):
        regular, old, moved = (self.message(i) for i in (101, 102, 103))
        ref = DiscordMessageRef(channel=42, message=101)
        await ServerState.track_information(ref)
        await ServerState.track_information(ref)
        sticky = await StickyMessage(id="102", channel_id="42", message_id="102", embed_type="Elo Information").insert()
        self.assertTrue(await self.posts.refresh())
        self.assertEqual((await ServerState.current()).elo_information_posts, [ref])
        first = regular.embeds[0].description
        self.assertIn(f"<t:{int(datetime(2026, 12, 7, 7, tzinfo=UTC).timestamp())}:D>", first)
        self.assertEqual(old.embeds[0].description, first)
        self.channel.fetch_message.reset_mock()
        self.assertTrue(await self.posts.refresh())
        self.channel.fetch_message.assert_not_awaited()
        self.assertTrue(await sticky.move("103", None))
        self.clock.now.return_value = datetime(2026, 11, 30, 7, tzinfo=UTC)
        self.assertTrue(await self.posts.refresh())
        for post in (regular, moved):
            for moment in (datetime(2026, 12, 21, 7, tzinfo=UTC), datetime(2027, 1, 4, 7, tzinfo=UTC)):
                ts = int(moment.timestamp())
                self.assertIn(f"<t:{ts}:D> · <t:{ts}:R>", post.embeds[0].description)
            self.assertTrue(post.embeds[0].description.endswith("**Hall of Fame**\nWinner"))
        self.assertEqual(old.embeds[0].description, first)
        self.assertTrue(await InformationPosts(self.bot).refresh())
        moved.edit.assert_awaited_once()
        self.channel.send.assert_not_awaited()

    async def test_publication_tracks_regular_and_sticky_copies_separately_and_skips_final(self):
        self.channel.send.side_effect = [SimpleNamespace(id=n) for n in (101, 102, 103, 104)]
        with patch("elo_bot.features.sticky.commands._bot_sticky_posts", set()):
            await self.posts.publish(self.channel, "Elo Information", sticky=False)
            await self.posts.publish(self.channel, "Elo Information", sticky=True)
            await self.posts.publish(self.channel, "Elo Information", sticky=False)
            await self.posts.publish(self.channel, "Elo Final", sticky=False)
        self.assertEqual(self.channel.send.await_count, 4)
        self.assertEqual((await ServerState.current()).elo_information_posts,
                         [DiscordMessageRef(channel=42, message=n) for n in (101, 103)])
        sticky, = await StickyMessage.for_channel("42")
        self.assertEqual((sticky.message_id, sticky.embed_type), ("102", "Elo Information"))

    async def test_refresh_changes_only_the_dates_even_if_the_surrounding_copy_changes(self):
        for number, heading in enumerate(("Hall of Fame", "Past Champions"), start=101):
            with self.subTest(heading=heading):
                message = self.message(number)
                original = (
                    "Season update\n**Elo Final** · <t:100:D> · <t:100:R>\n"
                    "**Season End** · <t:200:D> · <t:200:R>\n\n"
                    f"Registration opens soon.\n\n**{heading}**\nWinner"
                )
                message.embeds[0].description = original
                await ServerState.track_information(DiscordMessageRef(channel=42, message=number))
                self.assertTrue(await self.posts.refresh(force=True))
                selection = int(datetime(2026, 11, 23, 7, tzinfo=UTC).timestamp())
                end = int(datetime(2026, 12, 7, 7, tzinfo=UTC).timestamp())
                expected = original.replace("<t:100:", f"<t:{selection}:").replace("<t:200:", f"<t:{end}:")
                self.assertEqual(message.embeds[0].description, expected)

    async def test_final_start_freezes_the_schedule_and_cancellation_reopens_it(self):
        message = self.message(111)
        await ServerState.track_information(DiscordMessageRef(channel=42, message=111))
        final = await EloFinal(id=ObjectId.from_datetime(datetime(2026, 11, 27, tzinfo=UTC)),
                               season_number=17, active=True).insert()
        self.clock.now.return_value = datetime(2026, 12, 12, tzinfo=UTC)
        self.assertTrue(await self.posts.refresh())
        self.assertIn(f"<t:{int(datetime(2026, 12, 7, 7, tzinfo=UTC).timestamp())}:D>", message.embeds[0].description)
        await final.set({"state": "CANCELLED", "active": False})
        self.assertTrue(await self.posts.refresh())
        self.assertIn(f"<t:{int(datetime(2027, 1, 4, 7, tzinfo=UTC).timestamp())}:D>", message.embeds[0].description)

    async def test_retry_after_unconfirmed_edit_and_forget_deleted_post(self):
        message = self.message(111)
        ref = DiscordMessageRef(channel=42, message=111)
        await ServerState.track_information(ref)
        edit = message.edit
        message.edit = AsyncMock(return_value=None)
        with self.assertLogs(level="ERROR"):
            self.assertFalse(await self.posts.refresh())
        self.assertEqual((await ServerState.current()).elo_information_posts, [ref])
        message.edit = edit
        self.assertTrue(await self.posts.refresh())
        edit.assert_awaited_once()
        self.messages.clear()
        self.assertTrue(await self.posts.refresh(force=True))
        self.assertEqual((await ServerState.current()).elo_information_posts, [])
        self.channel.send.assert_not_awaited()

    async def test_startup_adopts_only_the_bots_latest_information_post(self):
        self.bot.user.id = BOT_ID
        self.channel.id = INFO_CHANNEL
        foreign, latest, old = self.message(103), self.message(102, BOT_ID), self.message(101, BOT_ID)
        self.channel.history.return_value.__aiter__.return_value = [foreign, latest, old]
        self.assertTrue(await self.posts.refresh())
        self.assertEqual((await ServerState.current()).elo_information_posts,
                         [DiscordMessageRef(channel=INFO_CHANNEL, message=102)])
        latest.edit.assert_awaited_once()
        old.edit.assert_not_awaited()
        foreign.edit.assert_not_awaited()
