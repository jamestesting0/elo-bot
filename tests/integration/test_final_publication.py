from unittest.mock import AsyncMock, MagicMock, patch
from io import BytesIO
from types import SimpleNamespace

import interactions as ipy
from interactions.models.discord.message import process_message_payload
from PIL import Image

from tests.integration._final_fixture import FinalScenarioCase
from elo_bot.features.finals.head_to_head import render_head_to_head
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view, reset_bracket, set_nickname
from elo_bot.features.finals.matches import bind_thread, end_match_announcement
from elo_bot.features.finals.publication import bracket_signature, publish_bracket
from elo_bot.core.finals import FinalError
from elo_bot.config.ids import FINAL_CHANNEL, FINAL_NOTIFICATION_ROLE, LVL1_ROLES
from elo_bot.config.presentation import GREEN_COLOR, RED_COLOR
from elo_bot.discord.embeds import embed_color, v2_footer_text
from elo_bot.db import EloFinal, Match
from elo_bot.extensions.final import FinalCommands
from elo_bot.features.tokens.bets import BetAction, apply_bet, close_market, open_market
from elo_bot.features.tokens.round_betting import publish_betting_round
from elo_bot.features.finals.recovery import recover_final
from elo_bot.features.finals.replacement import replace_entrant
from elo_bot.features.finals.result_publication import publish_result
from elo_bot.features.hosting.start_ui import spectate_button
from elo_bot.features.matches.publication_state import restore_match_publication
from elo_bot.features.finals.predictions import PredictionAction, begin_prediction, change_prediction_state, apply_prediction_action
from elo_bot.db.final_models import FinalPrediction
from elo_bot.features.finals.results import FinalResultSubmission, submit_result
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.features.matches.recovery import repair_match_messages
from elo_bot.db.token_models import FinalBet, FinalBettingMarket, TokenWallet
from tests.integration._final_ui_fixture import round_select


class TestFinalPublication(FinalScenarioCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        rendering = patch("elo_bot.features.finals.publication.render_bracket", return_value=b"bracket-image")
        rendering.start()
        self.addCleanup(rendering.stop)
        self.final = await confirm_bracket(await self.roster(8), "manager")
        self.message = MagicMock(id=100, pinned=False, pin=AsyncMock(), edit=AsyncMock())
        self.channel = MagicMock(send=AsyncMock(return_value=self.message), fetch_message=AsyncMock(return_value=self.message))
        self.messages = {"100": self.message}

        async def send(**payload):
            message_id = 99 + self.channel.send.await_count
            message = self.message if message_id == 100 else MagicMock(
                 id=message_id, pinned=False, pin=AsyncMock(), edit=AsyncMock())
            message.author.id = 42
            message.nonce = payload.get("nonce")
            message.components = payload.get("components") or []
            message.attachments = [SimpleNamespace(filename=file.file_name, description=file.description,
                url=f"https://cdn.discordapp.com/attachments/{FINAL_CHANNEL}/{message_id}/{file.file_name}?signed=1")
                for file in payload.get("files") or []]
            self.messages[str(message.id)] = message
            return message

        self.send = send
        self.channel.send.side_effect = send
        self.channel.id = FINAL_CHANNEL
        self.channel.fetch_message.side_effect = lambda message_id, **_: self.messages[str(message_id)]
        self.channel.fetch_messages = AsyncMock(side_effect=lambda **kwargs: list(self.messages.values()))
        self.channel.guild.fetch_member = AsyncMock(return_value=None)
        self.bot = MagicMock(fetch_channel=AsyncMock(return_value=self.channel))
        self.bot.user.id = 42
        self.message.author.id = 42

    async def save_result(self, announcement: str | None = None):
        source = await self.scheduled_pairing(self.final, "QF1")
        await source.set({"thread": "777", "msg": announcement})
        await bind_thread(self.final, source, "777")
        self.final = await final_for_view()
        node = self.final.nodes["QF1"]
        return await submit_result(FinalResultSubmission(
            final_id=self.final.id, node_id=node.id, actor_id="manager", operation_key="publication-result",
            expected_version=0, contestant_revision=node.contestant_revision, attempt=node.attempt,
            scores={user: ["3.100" if side == 0 else "2.80"] * 7
                    for side, user in enumerate(node.contestants)},
        ))

    async def test_completed_recovery_removes_pending_copy_without_duplicate_result_post(self):
        result = await self.save_result()
        self.assertTrue((await final_for_view()).repair_pending)
        self.assertEqual(await recover_final(self.final, bot=self.bot), [])
        current = await final_for_view()
        progress = current.result_progress[result.id]
        self.assertFalse(current.repair_pending)
        self.assertFalse(progress.published_repair_pending)
        self.assertTrue(progress.completed)
        self.assertEqual(self.channel.send.await_count, 3)
        self.assertNotEqual(current.bracket_message_id, progress.message_id)
        self.assertIn("**Recovery**", [field.name for field in self.channel.send.await_args_list[0].kwargs["embed"].fields])
        self.assertNotIn("**Recovery**", [field.name for field in self.message.edit.await_args.kwargs["embed"].fields])
        self.message.edit.assert_awaited_once()
        await recover_final(current, bot=self.bot)
        self.message.edit.assert_awaited_once()

    async def test_result_ends_the_start_announcement_and_removes_spectate_once(self):
        announcement = MagicMock(id=300, edit=AsyncMock())
        announcement.author.id = 42
        announcement.embeds = [ipy.Embed(title="**QF1 · Match Started**", description="Spectate in the host clan.")]
        announcement.components = [ipy.ActionRow(spectate_button("live_spectate|TOKEN|100"))]
        self.messages["300"] = announcement
        result = await self.save_result(announcement="300")
        # Recovery runs for every result under other threads' locks, so it never takes a match lock itself.
        self.assertEqual(await recover_final(self.final, bot=self.bot), [])
        announcement.edit.assert_not_awaited()
        self.assertTrue(await end_match_announcement(self.bot, result.source_match_id))
        announcement.edit.assert_awaited_once()
        edit = announcement.edit.await_args.kwargs
        self.assertEqual(edit["components"], [])
        self.assertEqual(edit["embeds"][0].title, "**QF1 · Match Ended**")
        self.assertEqual(edit["embeds"][0].color, RED_COLOR)
        announcement.embeds, announcement.components = edit["embeds"], []
        self.assertTrue(await end_match_announcement(self.bot, result.source_match_id))
        announcement.edit.assert_awaited_once()

    async def test_reason_describes_both_ended_match_embeds_and_the_thread_embed_ends(self):
        def match_message(message_id):
            message = MagicMock(id=message_id, edit=AsyncMock())
            message.author.id = 42
            message.embeds = [ipy.Embed(title="**QF1 · Match Started**", color=GREEN_COLOR,
                                        fields=[ipy.EmbedField(name="**Time**", value="<t:1:F>")])]
            message.components = [ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.DANGER, label="Abort",
                                                            custom_id="abort|TOKEN"))]
            self.messages[str(message_id)] = message
            return message

        announcement, thread_message = match_message(300), match_message(400)
        result = await self.save_result(announcement="300")
        # A live match binds one thread message to both players.
        await (await Match.get(result.source_match_id)).set({"old_msgs": ["400", "400"], "is_war": False})

        self.assertTrue(await end_match_announcement(self.bot, result.source_match_id, reason="Player 8 no-show"))
        for message in (announcement, thread_message):
            message.edit.assert_awaited_once()
            embed = message.edit.await_args.kwargs["embeds"][0]
            self.assertEqual(embed.title, "**QF1 · Match Ended**")
            self.assertEqual(embed.color, RED_COLOR)
            self.assertEqual(embed.description, "**Reason:** Player 8 no-show")
            self.assertEqual([field.name for field in embed.fields], ["**Time**"])
            # A decided live match leaves no hosting controls, as for a normal match.
            self.assertEqual(message.edit.await_args.kwargs["components"], [])

        # A first result has no reason and leaves an ended embed's description alone.
        thread_message.embeds = thread_message.edit.await_args.kwargs["embeds"]
        thread_message.components = []
        self.assertTrue(await end_match_announcement(self.bot, result.source_match_id))
        thread_message.edit.assert_awaited_once()

    async def test_repair_restores_the_reason_when_the_edit_after_submission_failed(self):
        thread_message = MagicMock(id=400, edit=AsyncMock(), components=[])
        thread_message.author.id = 42
        thread_message.embeds = [ipy.Embed(title="**QF1 · Match Started**", color=GREEN_COLOR,
                                           fields=[ipy.EmbedField(name="**Time**", value="<t:1:F>")])]
        self.messages["400"] = thread_message
        result = await self.save_result()
        await (await Match.get(result.source_match_id)).set({"old_msgs": ["400", "400"]})
        await (await FinalMatchResult.get(result.id)).set({"reason": "Corrected district 3"})

        async def history(**_):
            yield thread_message

        self.channel.history = history
        await repair_match_messages(self.bot)

        embed = thread_message.edit.await_args.kwargs["embeds"][0]
        self.assertEqual(embed.title, "**QF1 · Match Ended**")
        self.assertEqual(embed.description, "**Reason:** Corrected district 3")

    async def test_legacy_pending_post_edit_failure_retains_result_and_retry_clears_copy(self):
        result = await self.save_result()
        await recover_final(self.final, bot=self.bot)
        path = f"result_progress.{result.id}.published_repair_pending"
        await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id}, {"$unset": {path: ""}})
        self.message.edit.reset_mock()
        self.message.edit.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        pending = await recover_final(await final_for_view(), bot=self.bot)
        self.assertEqual(pending, ["QF1 result saved; publication remains pending."])
        current = await final_for_view()
        self.assertEqual(current.nodes["QF1"].result_id, result.id)
        self.assertFalse(current.repair_pending)
        self.assertIsNotNone(current.result_progress[result.id].error)
        self.message.edit.assert_awaited_once()
        self.message.edit.side_effect = None
        self.assertEqual(await recover_final(current, bot=self.bot), [])
        current = await final_for_view()
        self.assertIsNone(current.result_progress[result.id].error)
        self.assertFalse(current.result_progress[result.id].published_repair_pending)
        self.assertNotIn("**Recovery**", [field.name for field in self.message.edit.await_args.kwargs["embed"].fields])
        self.assertEqual(self.channel.send.await_count, 3)

    async def test_pin_failure_preserves_bound_post_and_retry_does_not_duplicate(self):
        self.message.pin.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        with self.assertRaises(FinalError):
            await publish_bracket(self.bot, self.final)
        current = await final_for_view()
        self.assertEqual(current.bracket_message_id, "100")
        self.assertTrue(current.publication_pending)
        self.assertIsNotNone(current.publication_error)
        self.message.pin.side_effect = None
        await publish_bracket(self.bot, current)
        self.channel.send.assert_awaited_once()
        self.message.edit.assert_awaited_once()
        self.assertFalse((await final_for_view()).publication_pending)

    async def test_recovery_does_not_repost_a_deleted_cancelled_bracket(self):
        await self.final.set({"active": False, "state": "CANCELLED", "bracket_message_id": "999",
                              "bracket_send_attempted": True, "publication_pending": True})
        self.channel.fetch_message.side_effect = ipy.errors.NotFound(MagicMock(status=404))
        self.channel.fetch_messages.return_value = []
        self.channel.fetch_messages.side_effect = None

        self.assertEqual(await recover_final(self.final, bot=self.bot), [])

        self.channel.send.assert_not_awaited()
        saved = await EloFinal.get(self.final.id)
        self.assertIsNone(saved.bracket_message_id)
        self.assertFalse(saved.publication_pending)

    async def test_header_change_alone_does_not_recreate_a_deleted_active_bracket(self):
        message = await publish_bracket(self.bot, self.final)
        current = await final_for_view()
        await current.set({"bracket_signature": "older-presentation"})
        message.edit.side_effect = ipy.errors.Forbidden(MagicMock(status=403))
        self.assertTrue(await recover_final(current, bot=self.bot))
        self.channel.fetch_message.side_effect = ipy.errors.NotFound(MagicMock(status=404))
        self.channel.fetch_messages.side_effect = None
        self.channel.fetch_messages.return_value = []

        self.assertEqual(await recover_final(current, bot=self.bot), [])

        self.channel.send.assert_awaited_once()
        message.pin.assert_awaited_once()
        self.assertIsNone((await final_for_view()).bracket_message_id)

        # The saved post is gone, but a manager's recovery still posts the ongoing bracket again.
        self.assertIn("Final updates are complete.", await self.manager_recover())
        self.assertEqual(self.channel.send.await_count, 2)
        restored = await final_for_view()
        self.assertEqual(restored.bracket_message_id, "101")
        self.messages["101"].pin.assert_awaited_once()
        self.assertNotEqual(self.messages["101"].nonce, message.nonce)
        self.assertFalse(restored.publication_pending)

    def delete_posts(self, *message_ids):
        deleted = {str(message_id) for message_id in message_ids}
        for message_id in deleted:
            del self.messages[message_id]

        def fetch(message_id, **_):
            if str(message_id) not in self.messages:
                raise ipy.errors.NotFound(MagicMock(status=404, reason="Not Found"))
            return self.messages[str(message_id)]

        self.channel.fetch_message.side_effect = fetch

    async def manager_recover(self) -> str:
        self.bot.ext = {}
        cog = FinalCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, bot=self.bot, guild_id=self.final.guild_id,
                        defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: role in LVL1_ROLES
        await cog.final_recover.callback.func(cog, ctx)
        return ctx.send.await_args.args[0]

    async def test_manager_recover_reposts_a_deleted_bracket_and_betting_board_once(self):
        await publish_bracket(self.bot, self.final)
        await open_market(self.final, "QF2")
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        current = await final_for_view()
        board = current.betting_posts["Quarterfinals"].message_id
        old_nonces = {self.messages["100"].nonce, self.messages[board].nonce}
        self.delete_posts("100", board)
        sends = self.channel.send.await_count

        # The background recovery leaves deleted posts alone; only a manager's recovery restores them.
        self.assertEqual(await recover_final(current, bot=self.bot), [])
        self.assertEqual(self.channel.send.await_count, sends)
        self.assertIn("Final updates are complete.", await self.manager_recover())

        restored = await final_for_view()
        self.assertEqual(self.channel.send.await_count, sends + 2)
        ids = [restored.bracket_message_id, restored.betting_posts["Quarterfinals"].message_id]
        self.assertTrue(all(post_id in self.messages for post_id in ids))
        self.assertTrue(set(ids).isdisjoint({"100", board}))
        self.messages[restored.bracket_message_id].pin.assert_awaited_once()
        self.assertTrue({self.messages[post_id].nonce for post_id in ids}.isdisjoint(old_nonces))
        self.assertFalse(restored.publication_pending)
        self.assertIsNone(restored.betting_posts["Quarterfinals"].error)

        # Posts that still exist are left as they are.
        self.assertIn("Final updates are complete.", await self.manager_recover())
        self.assertEqual(self.channel.send.await_count, sends + 2)
        self.messages[restored.bracket_message_id].edit.assert_not_awaited()

    async def test_recover_refreshes_bound_legacy_headers_without_reposting(self):
        result = await self.save_result()
        await recover_final(self.final, bot=self.bot)
        current = await final_for_view()
        lineup = await self.channel.send()
        await current.set({"lineup_message_id": str(lineup.id)})
        source = await self.scheduled_pairing(current, "QF2", is_war=False)
        announcement = await self.channel.send()
        await source.set({"thread": "778", "msg": str(announcement.id)})
        await bind_thread(current, source, "778")
        current = await final_for_view()
        await current.set({"bracket_signature": await bracket_signature(current)})
        progress = current.result_progress[result.id]
        legacy = (
            (lineup, "**Season 7 Elo Final · Lineup**", "**Lineup**"),
            (self.messages[current.bracket_message_id], "**Season 7 Final · Bracket**", "**Bracket**"),
            (self.messages[progress.message_id], "**Season 7 Final · QF1**", "**QF1 · Result**"),
            (self.messages[progress.public_message_id], "**Season 7 Final · QF1**", "**QF1 · Result**"),
        )
        for post, title, _ in legacy:
            embed = ipy.Embed(title=title, description="Original description")
            embed.set_image(url="attachment://original.png")
            post.embeds = [embed]
            post.edit.reset_mock()
        announcement._channel_id = FINAL_CHANNEL
        announcement.embeds = [ipy.Embed(title="**Match Scheduled**", author=ipy.EmbedAuthor(name="Elo Final · QF2"),
                                       description="Original announcement")]
        announcement.components = []
        self.bot.ext = {}
        cog = FinalCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, bot=self.bot, guild_id=current.guild_id,
                        defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: role in LVL1_ROLES
        sends = self.channel.send.await_count

        await cog.final_recover.callback.func(cog, ctx)

        self.assertIn("Final updates are complete.", ctx.send.await_args.args[0])
        self.assertEqual(self.channel.send.await_count, sends)
        for post, _, title in legacy:
            post.edit.assert_awaited_once()
            payload = post.edit.await_args.kwargs
            self.assertEqual(set(payload), {"embeds"})
            embed = payload["embeds"][0]
            self.assertEqual(embed.title, title)
            self.assertEqual(embed.author.name, "Season 7 Final")
            self.assertEqual(embed.description, "Original description")
            self.assertEqual(embed.to_dict()["image"]["url"], "attachment://original.png")
            post.embeds = [embed]
        published = (await Match.get(source.id)).public_message_publication
        self.assertFalse(published.pending)
        self.assertEqual(published.embeds[0]["title"], "**QF2 · Match Scheduled**")
        self.assertEqual(published.embeds[0]["author"]["name"], "Season 7 Final")
        self.assertEqual(published.embeds[0]["description"], "Original announcement")

        current_header = ipy.Embed.from_dict(published.embeds[0])
        current_header.color = GREEN_COLOR
        announcement.embeds = [current_header]
        ping = f"<@&{FINAL_NOTIFICATION_ROLE}>"
        announcement.content = f'{ping}\n💡 **TIP:** "An old tip."'
        announcement.edit.reset_mock()
        announcement.edit.return_value = None
        await cog.final_recover.callback.func(cog, ctx)

        announcement.edit.assert_awaited_once()
        edit = announcement.edit.await_args.kwargs
        self.assertEqual(edit["content"], ping)
        self.assertEqual(edit["allowed_mentions"], {"parse": []})
        self.assertEqual(edit["embed"]["color"], embed_color())
        source = await Match.get(source.id)
        self.assertTrue(source.public_message_publication.pending)
        self.assertIn("QF2 match announcement", ctx.send.await_args.args[0])

        announcement.edit.return_value = announcement
        self.assertTrue(await restore_match_publication(announcement, source, None))
        replay = announcement.edit.await_args.kwargs
        self.assertEqual(replay["content"], ping)
        self.assertEqual(replay["allowed_mentions"], {"parse": []})
        self.assertEqual(replay["embeds"][0]["color"], embed_color())
        self.assertFalse((await Match.get(source.id)).public_message_publication.pending)
        self.assertEqual(self.channel.send.await_count, sends)

    async def test_bracket_reset_and_recreation_preserve_the_saved_nickname_on_the_same_post(self):
        self.channel.guild.fetch_member.side_effect = lambda user: SimpleNamespace(
            id=user, display_name=f"Discord {user}", username=f"discord{user}")
        await publish_bracket(self.bot, self.final)
        await set_nickname(self.final, "1", "Captain | Finalist")
        await reset_bracket(self.final)
        await recover_final(self.final, bot=self.bot)
        self.assertIn("Captain | Finalist", self.message.edit.await_args.kwargs["embed"].description)

        recreated = await confirm_bracket(await final_for_view(), "manager")
        await recover_final(recreated, bot=self.bot)
        current = await final_for_view()
        self.assertEqual(current.player_nicknames["1"], "Captain | Finalist")
        self.assertIn("1", current.nickname_overrides)
        self.assertEqual(current.bracket_message_id, str(self.message.id))
        self.assertIn("**[Captain | Finalist](<https://discordapp.com/users/1?tab=wishlist>)**",
                      self.message.edit.await_args.kwargs["embed"].fields[0].value)
        self.channel.send.assert_awaited_once()

    async def test_nickname_change_refreshes_both_published_result_cards_in_place(self):
        result = await self.save_result()
        await recover_final(self.final, bot=self.bot)
        current = await final_for_view()
        progress = current.result_progress[result.id]
        post_ids = (progress.message_id, progress.public_message_id)
        initial_sends = self.channel.send.await_count
        await set_nickname(current, "1", "Captain")

        await recover_final(current, bot=self.bot)

        progress = (await final_for_view()).result_progress[result.id]
        self.assertEqual((progress.message_id, progress.public_message_id), post_ids)
        self.assertEqual(progress.published_nicknames, {"1": "Captain"})
        self.assertEqual(self.channel.send.await_count, initial_sends)
        for post_id in post_ids:
            embed = self.messages[post_id].edit.await_args.kwargs["embed"]
            self.assertIn("**[Captain](<https://discordapp.com/users/1?tab=wishlist>)**", str(embed.to_dict()))

    async def test_nickname_command_updates_the_open_match_title_and_public_players_field(self):
        source = await self.scheduled_pairing(self.final, "QF1")
        await source.set({"thread": "777", "msg": "100"})
        await bind_thread(self.final, source, "777")
        self.message._channel_id = FINAL_CHANNEL
        self.message.components = []
        self.message.embeds = [ipy.Embed(title="**Match Scheduled**", fields=[ipy.EmbedField("**Players**", "Old names")])]
        self.channel.__class__ = ipy.GuildText
        self.channel.id = FINAL_CHANNEL
        thread = MagicMock(spec=ipy.ThreadChannel, id=777, edit=AsyncMock())
        thread.name = "🔵 QF1 · discord1 vs. discord8"
        self.bot.fetch_channel.side_effect = lambda channel_id, **_: thread if channel_id == 777 else self.channel
        self.bot.fetch_user = AsyncMock(side_effect=lambda user: ipy.User(
            id=user, client=self.bot, username=f"discord{user}", avatar=None))
        self.bot.ext = {}
        cog = FinalCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, bot=self.bot, guild_id=self.final.guild_id,
                        defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: role in LVL1_ROLES
        player = await self.bot.fetch_user(1)

        await cog.final_player_nick.callback.func(cog, ctx, player=player, nickname="Captain")

        thread.edit.assert_awaited_once_with(name="🔵 QF1 · Captain vs. discord8")
        fields = self.message.edit.await_args.kwargs["embed"]["fields"]
        self.assertIn("**[Captain](<https://discordapp.com/users/1?tab=wishlist>)**", fields[0]["value"])
        published = (await Match.get(source.id)).public_message_publication
        self.assertFalse(published.pending)
        self.channel.send.assert_not_awaited()

    async def test_uncertain_send_is_recovered_by_nonce_without_second_post(self):
        async def uncertain(**kwargs):
            self.message.nonce = kwargs["nonce"]
            raise ipy.errors.HTTPException(MagicMock(status=502, reason="Bad Gateway"))
        self.channel.send.side_effect = uncertain
        with self.assertRaises(FinalError):
            await publish_bracket(self.bot, self.final)
        current = await final_for_view()
        self.assertIsNone(current.bracket_message_id)
        self.channel.fetch_messages = AsyncMock(return_value=[self.message])
        await publish_bracket(self.bot, current)
        self.channel.send.assert_awaited_once()
        self.assertEqual((await final_for_view()).bracket_message_id, "100")

    async def test_changed_revision_during_send_remains_pending_for_current_render(self):
        async def change(**kwargs):
            await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id},
                {"$set": {"player_nicknames.1": "Changed"}, "$inc": {"revision": 1}})
            return self.message
        self.channel.send.side_effect = change
        with self.assertRaises(FinalError):
            await publish_bracket(self.bot, self.final)
        current = await final_for_view()
        self.assertEqual(current.bracket_message_id, "100")
        self.assertTrue(current.publication_pending)
        self.assertNotEqual(current.bracket_signature, await bracket_signature(current))
        await publish_bracket(self.bot, current)
        self.assertEqual((await final_for_view()).bracket_signature, await bracket_signature(current))

    async def test_closed_market_recovery_disables_the_published_betting_control(self):
        market = await open_market(self.final, "QF1")
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        payload = self.channel.send.await_args.kwargs
        self.assertEqual([option.value for option in round_select(payload).options], [market.id])
        gallery = payload["components"][0][2]
        self.assertEqual(gallery.items[0].media.url, f"attachment://{payload['files'][0].file_name}")
        self.assertIsNone(payload["files"][0].description)
        self.assertIsNone(gallery.items[0].to_dict().get("description"))
        await close_market(market.id)
        await recover_final(self.final, bot=self.bot)
        edit = self.message.edit.await_args.kwargs
        self.assertIsNone(round_select(edit))
        self.assertIn(" · Closed · ", edit["components"][0][1].content)
        self.assertIsNone(edit["files"])
        self.assertEqual(edit["attachments"], self.message.attachments)
        self.assertEqual(edit["components"][0][2].items[0].media.url, self.message.attachments[0].url.split("?")[0])
        current = await final_for_view()
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertNotEqual(current.bracket_message_id, current.betting_posts["Quarterfinals"].message_id)

    async def test_active_round_migrates_existing_cards_after_binding_one_board_without_touching_bets(self):
        markets = []
        for index in range(1, 5):
            market = await open_market(self.final, f"QF{index}")
            old_post = MagicMock(id=300 + index, edit=AsyncMock(), delete=AsyncMock())
            self.messages[str(old_post.id)] = old_post
            await market.set({"announcement_id": str(old_post.id), "announcement_channel_id": FINAL_CHANNEL,
                              "announcement_attempted": True})
            markets.append(market)
        bet = await apply_bet(BetAction(market_id=markets[0].id, user_id="9", contestant="1",
                                       amount=750, expected_version=0, action_key="before-round-board"))
        bet_before = (await FinalBet.get(bet.id)).model_dump()
        balance = (await TokenWallet.get(bet.wallet_id)).balance

        self.channel.send.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Board send denied"))
        with self.assertRaises(FinalError):
            await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertIsNone((await final_for_view()).betting_posts["Quarterfinals"].message_id)
        for market in markets:
            self.messages[market.announcement_id].edit.assert_not_awaited()

        self.channel.send.reset_mock(side_effect=True)
        self.channel.send.side_effect = self.send
        blocked = self.messages[markets[1].announcement_id]
        blocked.edit.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Redirect denied"))
        with self.assertRaises(FinalError):
            await publish_betting_round(self.bot, self.final, "Quarterfinals")
        board_id = (await final_for_view()).betting_posts["Quarterfinals"].message_id
        self.assertEqual(len(self.channel.send.await_args.kwargs["files"]), 4)
        card = self.channel.send.await_args.kwargs["components"][0]
        self.assertEqual(len(card[2].items), 4)
        discord_payload = process_message_payload(components=self.channel.send.await_args.kwargs["components"])
        self.assertTrue(discord_payload["flags"] & ipy.MessageFlags.IS_COMPONENTS_V2)
        self.assertNotIn("embeds", discord_payload)
        self.assertEqual([component["type"] for component in discord_payload["components"]], [17, 1])
        self.assertEqual(discord_payload["components"][0]["components"][2]["type"], 12)
        self.assertEqual(discord_payload["components"][0]["components"][-1]["content"], v2_footer_text())
        self.assertIn("750", card[1].content)
        self.assertEqual([option.value for option in round_select(self.channel.send.await_args.kwargs).options],
                         [market.id for market in markets])

        blocked.edit.side_effect = None
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.channel.send.assert_awaited_once()
        self.assertEqual((await final_for_view()).betting_posts["Quarterfinals"].message_id, board_id)
        for market in markets:
            old_post = self.messages[market.announcement_id]
            redirect = old_post.edit.await_args.kwargs
            self.assertTrue(redirect["content"].endswith(f"/{board_id}>)"))
            self.assertEqual((redirect["embeds"], redirect["components"], redirect["attachments"]), ([], [], []))
            old_post.delete.assert_not_awaited()
        self.assertEqual((await FinalBet.get(bet.id)).model_dump(), bet_before)
        self.assertEqual((await TokenWallet.get(bet.wallet_id)).balance, balance)

    async def test_board_send_with_lost_response_is_rebound_from_history(self):
        market = await open_market(self.final, "QF1")

        async def lose_response(**payload):
            board = await self.send(**payload)
            board.nonce = None
            board.attachments = []
            raise ipy.errors.HTTPException(MagicMock(status=502, reason="Response lost"))

        self.channel.send.side_effect = lose_response
        with self.assertRaises(FinalError):
            await publish_betting_round(self.bot, self.final, "Quarterfinals")
        pending = (await final_for_view()).betting_posts["Quarterfinals"]
        self.assertTrue(pending.attempted)
        self.assertIsNone(pending.message_id)

        self.channel.send.side_effect = self.send
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.channel.send.assert_awaited_once()
        self.assertEqual((await final_for_view()).betting_posts["Quarterfinals"].message_id, str(self.message.id))
        self.assertEqual(round_select(self.message.edit.await_args.kwargs).options[0].value, market.id)

    async def test_recover_repairs_a_detached_legacy_card_and_refreshes_the_same_board(self):
        market = await open_market(self.final, "QF4")
        await publish_bracket(self.bot, self.final)
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        current = await final_for_view()
        board_id = current.betting_posts["Quarterfinals"].message_id
        board = self.messages[board_id]
        board.attachments[0].description = "Old matchup description"
        await current.set({"betting_posts.Quarterfinals.signature": "old-presentation"})
        await market.set({"announcement_signature": f"round:{board_id}"})
        orphan = MagicMock(id=300, edit=AsyncMock(), nonce=None, components=[
            ipy.ActionRow(ipy.Button(label="Place / Edit Bet", style=ipy.ButtonStyle.PRIMARY,
                                     custom_id=f"betopen|{market.id}"))
        ])
        other = MagicMock(id=301, edit=AsyncMock(), components=orphan.components)
        orphan.author.id, other.author.id = self.bot.user.id, 900
        history = MagicMock()
        history.__aiter__.return_value = [orphan, other]
        self.channel.history.return_value = history
        self.bot.ext = {}
        cog = FinalCommands(self.bot)
        ctx = MagicMock(spec=ipy.SlashContext, bot=self.bot, guild_id=current.guild_id,
                        defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: role in LVL1_ROLES
        sends = self.channel.send.await_count

        orphan.edit.return_value = None
        await cog.final_recover.callback.func(cog, ctx)

        self.assertEqual(self.channel.send.await_count, sends)
        self.assertIn("QF Betting update pending", ctx.send.await_args.args[0])
        self.assertEqual((await final_for_view()).betting_posts["Quarterfinals"].message_id, board_id)
        orphan.edit.assert_awaited_once()
        other.edit.assert_not_awaited()
        payload = board.edit.await_args.kwargs
        self.assertEqual(payload["components"][0][0].content, "## S7 · Quarterfinal Betting")
        self.assertEqual(payload["attachments"], [])
        self.assertIsNone(payload["files"][0].description)
        gallery = payload["components"][0][2]
        self.assertIsNone(gallery.items[0].to_dict().get("description"))

        orphan.edit.return_value = orphan
        current = await final_for_view()
        self.assertIsNotNone(current.betting_posts["Quarterfinals"].error)
        self.assertEqual(await recover_final(current, bot=self.bot), [])
        self.assertEqual(orphan.edit.await_count, 2)
        self.assertIn(f"/{board_id}>)", orphan.edit.await_args.kwargs["content"])
        self.assertIsNone((await final_for_view()).betting_posts["Quarterfinals"].error)
        self.assertEqual(self.channel.send.await_count, sends)

    async def test_market_poster_uses_current_nicknames_and_seeds_and_refreshes_the_same_post(self):
        images = []

        async def send(**payload):
            with Image.open(BytesIO(payload["files"][0].file.getvalue())) as image:
                images.append((image.size, image.format))
            return await self.send(**payload)

        self.channel.send.side_effect = send
        await open_market(self.final, "QF1")
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertEqual(images, [((1672, 941), "WEBP")])
        self.channel.send.side_effect = self.send
        stored = (await final_for_view()).betting_posts["Quarterfinals"]
        nickname = "Al Pal | (っ◔ᴗ◔)っ ♥ asmo ♥"
        member = SimpleNamespace(id=1, display_name=nickname, username="al.pal",
                                 display_avatar=SimpleNamespace(fetch=AsyncMock(return_value=b"")))
        self.channel.guild.fetch_member.side_effect = {"1": member}.get
        await self.final.set({"player_nicknames.1": nickname, "seed_elo.8": 2000})

        expected = render_head_to_head(("Al Pal asmo", "Player 8"), (None, None), (2, 1), image_format="WEBP")

        async def edit(**payload):
            self.assertEqual(payload["files"][0].file.getvalue(), expected)
            return self.messages[stored.message_id]

        self.messages[stored.message_id].edit.side_effect = edit
        with patch("elo_bot.features.finals.graphic_labels.FALLBACK_FONTS", ()):
            self.assertEqual(await recover_final(await final_for_view(), bot=self.bot), [])
        updated = (await final_for_view()).betting_posts["Quarterfinals"]
        payload = self.messages[stored.message_id].edit.await_args.kwargs
        self.assertIsNone(payload["files"][0].description)
        self.assertEqual(updated.message_id, stored.message_id)
        self.assertEqual(payload["attachments"], [])
        self.assertIsNone(updated.error)

    async def test_failed_market_poster_keeps_betting_usable_and_retries_the_same_post(self):
        market = await open_market(self.final, "QF1")
        with patch("elo_bot.features.tokens.round_betting.final_matchup_attachment", new=AsyncMock(return_value=None)):
            with self.assertRaises(FinalError):
                await publish_betting_round(self.bot, self.final, "Quarterfinals")
        stored = (await final_for_view()).betting_posts["Quarterfinals"]
        self.assertEqual((await FinalBettingMarket.get(market.id)).state, "OPEN")
        self.assertIsNotNone(stored.error)
        payload = self.channel.send.await_args.kwargs
        self.assertEqual(round_select(payload).options[0].value, market.id)
        self.assertIsNone(payload["files"])
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        updated = (await final_for_view()).betting_posts["Quarterfinals"]
        self.assertEqual(updated.message_id, stored.message_id)
        self.assertIsNone(updated.error)
        self.assertIsInstance(self.message.edit.await_args.kwargs["components"][0][2], ipy.MediaGalleryComponent)
        self.channel.send.assert_awaited_once()

    async def test_replaced_market_refunds_and_reuses_the_round_board(self):
        market = await open_market(self.final, "QF1")
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        stored = (await final_for_view()).betting_posts["Quarterfinals"]
        replaced = await replace_entrant(await final_for_view(), "8", "9", "Replacement")
        self.assertEqual(await recover_final(replaced.final, bot=self.bot), [])
        refunded = await FinalBettingMarket.get(market.id)
        self.assertEqual(refunded.state, "REFUNDED")
        self.assertIsNone(round_select(self.messages[stored.message_id].edit.await_args.kwargs))
        current = await open_market(replaced.final, "QF1")
        await publish_betting_round(self.bot, replaced.final, "Quarterfinals")
        payload = self.messages[stored.message_id].edit.await_args.kwargs
        self.assertIsNone(payload["files"][0].description)
        self.assertEqual(round_select(payload).options[0].value, current.id)

    async def test_market_changed_during_send_republishes_latest_state_without_pending_error(self):
        market = await open_market(self.final, "QF1")
        async def close(**kwargs):
            await close_market(market.id)
            return self.message
        self.channel.send.side_effect = close
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertEqual(self.channel.send.await_count, 1)
        self.message.edit.assert_awaited_once()
        self.assertIsNone(round_select(self.message.edit.await_args.kwargs))
        self.channel.history.assert_not_called()
        post = (await EloFinal.get(self.final.id)).betting_posts["Quarterfinals"]
        self.assertIsNone(post.error)
        self.assertEqual(post.message_id, str(self.message.id))
    async def test_prediction_click_during_publication_does_not_invalidate_the_bracket(self):
        await change_prediction_state(self.final, True)

        async def prediction_click(**payload):
            draft = await begin_prediction(await final_for_view(), "9")
            await apply_prediction_action(PredictionAction(final_id=self.final.id, user_id="9",
                session_revision=draft.session_revision, action="pick", node_id="QF1", choice="1"))
            return self.message

        self.channel.send.side_effect = prediction_click
        await publish_bracket(self.bot, await final_for_view())
        current = await final_for_view()
        self.assertFalse(current.publication_pending)
        self.assertEqual(current.bracket_signature, await bracket_signature(current))
        self.assertEqual((await FinalPrediction.get(f"{current.id}:9")).draft, {"QF1": "1"})
        self.channel.send.assert_awaited_once()

    async def test_unlocatable_posts_are_replaced_and_their_saved_ids_are_reused(self):
        self.channel.fetch_messages = AsyncMock(return_value=[])
        await self.final.set({"bracket_send_attempted": True})
        await publish_bracket(self.bot, self.final)
        self.assertEqual((await final_for_view()).bracket_message_id, "100")
        await publish_bracket(self.bot, self.final)
        self.assertEqual(self.channel.send.await_count, 1)
        await open_market(self.final, "QF2")
        await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id}, {"$set": {
            "betting_posts.Quarterfinals": {"attempted": True, "message_id": "999"}}})
        self.channel.fetch_message.side_effect = ipy.errors.NotFound(MagicMock(status=404, reason="Not Found"))
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertEqual((await final_for_view()).betting_posts["Quarterfinals"].message_id, "101")
        self.channel.fetch_message.side_effect = lambda message_id: self.messages[str(message_id)]
        await publish_betting_round(self.bot, self.final, "Quarterfinals")
        self.assertEqual(self.channel.send.await_count, 2)
        result = await self.save_result()
        await EloFinal.get_pymongo_collection().update_one({"_id": self.final.id}, {"$set": {
            f"result_progress.{result.id}.send_attempted": True}})
        await publish_result(self.bot, self.final, result)
        progress = (await final_for_view()).result_progress[result.id]
        self.assertEqual(progress.message_id, "102")
        self.assertTrue(progress.published)
        self.assertIsNone(progress.error)
        await publish_result(self.bot, self.final, result)
        self.assertEqual(self.channel.send.await_count, 4)
