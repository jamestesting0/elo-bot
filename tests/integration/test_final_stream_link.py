from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from pymongo.errors import OperationFailure

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.db import Match
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.features.finals.announcement_board import attach_scoreboard
from elo_bot.features.finals.bracket_ui import bracket_controls
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view
from elo_bot.features.finals.matches import bind_thread, prepare_match
from elo_bot.features.finals.recovery import recover_final
from elo_bot.features.finals.result_publication import publish_result
from elo_bot.features.finals.results import FinalResultSubmission, submit_result
from elo_bot.features.hosting.start_ui import spectate_button
from elo_bot.features.matches.messages import (
    MatchMessageState, mark_match_message_ended, publish_match_message,
)
from elo_bot.features.matches.thread_cleanup import prepare_deleted_thread_locked
from tests.integration._final_ui_fixture import FinalUICase

STREAM = "https://twitch.tv/spyke"


def buttons(components) -> list[tuple[str | None, str | None]]:
    return [(button.label, button.url) for row in components for button in row.components]


class TestFinalStreamLink(FinalUICase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.final = await confirm_bracket(self.final, "9")
        self.source = await prepare_match(self.final, "QF1")
        await self.source.set({"thread": "777", "msg": "500", "is_war": False,
                               "routing_channel_id": self.final.channel_id})
        await bind_thread(self.final, self.source, "777")
        self.post = MagicMock(id=500, attachments=[], _channel_id=self.final.channel_id)
        self.post.author.id = 42
        self.post.embeds = [ipy.Embed(title="**QF1 · Match Started**")]
        self.post.components = [ipy.ActionRow(spectate_button("live_spectate|TOKEN|1"))]

        async def edit(**payload):
            self.post.components = payload.get("components", self.post.components)
            self.post.embeds = payload.get("embeds", self.post.embeds)
            return self.post

        self.post.edit = AsyncMock(side_effect=edit)
        self.posts["500"] = self.post

    def staff(self, role_ids=LVL2_ROLES, *, component=False):
        ctx = self.context(component=component)
        ctx.author.has_role.side_effect = lambda role: role in role_ids
        return ctx

    async def open_form(self, target) -> MagicMock:
        ctx = self.staff()
        ctx.target = target
        await self.cog.final_stream_link.callback.func(self.cog, ctx)
        return ctx

    async def save(self, stream: str, *, role_ids=LVL2_ROLES) -> str:
        ctx = self.staff(role_ids)
        ctx.custom_id = f"finalstream|{self.source.id}"
        await self.cog.final_stream_link_save.callback.func(self.cog, ctx, stream=stream)
        return ctx.send.await_args.args[0]

    async def stream_url(self) -> str | None:
        return (await Match.get(self.source.id)).stream_url

    async def test_a_helper_adds_changes_and_removes_the_watch_button(self):
        form = (await self.open_form(self.post)).send_modal.await_args.args[0]
        self.assertEqual(form.custom_id, f"finalstream|{self.source.id}")
        self.assertEqual(form.title, "QF1 · Stream Link")

        self.assertEqual(await self.save(f"  {STREAM}  "), f"{SUCCESS_EMOJI} Stream link saved.")
        self.assertEqual(await self.stream_url(), STREAM)
        # Watch sits beside Spectate on the announcement.
        self.assertEqual(buttons(self.post.components), [("Spectate", None), ("Watch", STREAM)])
        self.assertEqual(self.post.components[0].components[1].style, ipy.ButtonStyle.LINK)
        self.assertEqual(self.post.components[0].components[1].emoji.name, "youtube")

        reopened = (await self.open_form(self.post)).send_modal.await_args.args[0]
        self.assertEqual(reopened.components[0].value, STREAM)
        await self.save("https://youtube.com/live/abc")
        self.assertEqual(buttons(self.post.components), [("Spectate", None), ("Watch", "https://youtube.com/live/abc")])

        self.assertEqual(await self.save(""), f"{SUCCESS_EMOJI} Stream link removed.")
        self.assertIsNone(await self.stream_url())
        self.assertEqual(buttons(self.post.components), [("Spectate", None)])

    async def test_invalid_links_other_posts_and_players_are_refused(self):
        self.assertEqual(await self.save("twitch.tv/spyke"),
                         f"{ERROR_EMOJI} Enter a full link, e.g. https://twitch.tv/name.")
        player = await self.save(STREAM, role_ids=())
        self.assertEqual(player, f"{ERROR_EMOJI} You do not have permission to interact with this component!")
        self.assertIsNone(await self.stream_url())
        self.post.edit.assert_not_awaited()

        other = MagicMock(id=999)
        other.author.id = 42
        refused = await self.open_form(other)
        refused.send_modal.assert_not_awaited()
        self.assertEqual(refused.send.await_args.args[0], f"{ERROR_EMOJI} Use this on an Elo Final match post.")

    async def test_watch_stays_after_the_match_ends_and_returns_when_it_starts_again(self):
        await self.save(STREAM)
        await attach_scoreboard(self.post, b"board", ended=True)
        self.assertEqual(buttons(self.post.components), [("Watch", STREAM)])

        # Ending again and the repair sweep find no controls to clear; a link button is not one.
        self.post.edit.reset_mock()
        await mark_match_message_ended(self.post, clear_controls=True)
        self.post.edit.assert_not_awaited()

        # A restart republishes the post's controls; the saved link comes back with them.
        source = await Match.get(self.source.id)
        await publish_match_message(
            self.context(), source, MatchMessageState.capture(source, 0), embed=ipy.Embed(title="**Match Started**"),
            components=[ipy.ActionRow(spectate_button("live_spectate|TOKEN|2"))], existing_message=self.post,
            public_channel=self.channel,
        )
        self.assertEqual(buttons(self.post.components), [("Spectate", None), ("Watch", STREAM)])

    async def test_the_bracket_match_card_shows_watch(self):
        await self.save(STREAM)
        ctx = self.staff(component=True)
        ctx.custom_id = (await bracket_controls(await final_for_view()))[0].components[0].custom_id
        ctx.values = ["QF1"]
        await self.cog.final_match_select.callback.func(self.cog, ctx)
        self.assertIn(("Watch", STREAM), buttons(ctx.send.await_args.kwargs["components"]))

    async def publish_played_result(self) -> FinalMatchResult:
        final = await final_for_view()
        node = final.nodes["QF1"]
        result = await submit_result(FinalResultSubmission(
            final_id=final.id, node_id=node.id, actor_id="9", operation_key="stream-result", expected_version=0,
            contestant_revision=node.contestant_revision, attempt=node.attempt,
            scores={node.contestants[0]: ["3.100"] * 7, node.contestants[1]: ["2.80"] * 7},
        ))
        await publish_result(self.bot, final, result)
        return result

    async def select_result(self, node_id: str) -> MagicMock:
        menu = (await bracket_controls(await final_for_view()))[0].components[0]
        ctx, transport = self.library_context(menu.custom_id, selection=node_id)
        await self.cog.final_match_select.callback.func(self.cog, ctx)
        return transport

    async def test_the_finished_bracket_card_keeps_latest_watch_after_cleanup_and_correction(self) -> None:
        await self.save(STREAM)
        result = await self.publish_played_result()
        latest_link = "https://youtube.com/watch?v=vod"
        await self.save(latest_link)
        await prepare_deleted_thread_locked(self.bot, self.source.thread)
        self.assertIsNone(await Match.get(self.source.id))
        self.posts.pop(str(self.post.id))
        self.channel.fetch_message.side_effect = lambda message_id, **_: self.posts.get(str(message_id))
        await recover_final(await final_for_view())
        winner, loser = result.snapshot.contestants
        corrected = await submit_result(FinalResultSubmission(
            final_id=self.final.id, node_id=result.node_id, actor_id="9", operation_key="stream-correction",
            expected_version=result.version, contestant_revision=result.contestant_revision, attempt=result.attempt,
            reason="Score correction", scores={winner: ["3.100"] * 7, loser: ["2.81"] * 7},
        ))

        transport = await self.select_result(corrected.node_id)
        payload = transport.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["embeds"][0]["image"]["url"], "attachment://scoreboard.png")
        self.assertEqual(
            [(button["label"], button["style"], button["url"])
             for row in payload["components"] for button in row["components"]],
            [("Watch", ipy.ButtonStyle.LINK, latest_link)],
        )

    async def test_failed_stream_archive_keeps_match_and_its_watch_link(self) -> None:
        await self.save(STREAM)
        result = await self.publish_played_result()

        with patch.object(FinalMatchResult.get_pymongo_collection(), "update_one",
                          side_effect=OperationFailure("stream archive write failed")), self.assertRaises(OperationFailure):
            await prepare_deleted_thread_locked(self.bot, self.source.thread)

        self.assertEqual(await self.stream_url(), STREAM)
        transport = await self.select_result(result.node_id)
        payload = transport.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["components"][0]["components"][0]["url"], STREAM)

    async def test_removing_watch_stays_effective_after_cleanup_when_announcement_edit_fails(self) -> None:
        await self.save(STREAM)
        result = await self.publish_played_result()
        self.post.edit.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        with self.assertRaises(ipy.errors.HTTPException):
            await self.save("")
        self.assertEqual(buttons(self.post.components), [("Watch", STREAM)])
        await prepare_deleted_thread_locked(self.bot, self.source.thread)

        transport = await self.select_result(result.node_id)
        payload = transport.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["embeds"][0]["image"]["url"], "attachment://scoreboard.png")
        self.assertEqual(payload["components"], [])

    async def test_stream_edit_rejects_a_match_deleted_while_waiting_for_its_lock(self) -> None:
        await self.save(STREAM)
        result = await self.publish_played_result()

        async def delete_match() -> None:
            await prepare_deleted_thread_locked(self.bot, self.source.thread)

        with patch("elo_bot.features.finals.stream_links.match_message_lock") as locked:
            locked.return_value.__aenter__.side_effect = delete_match
            reply = await self.save("https://youtube.com/watch?v=too-late")

        self.assertTrue(reply.startswith(str(ERROR_EMOJI)))
        self.assertIsNone(await Match.get(self.source.id))
        transport = await self.select_result(result.node_id)
        payload = transport.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["components"][0]["components"][0]["url"], STREAM)

    async def test_older_finished_bracket_card_uses_public_watch_when_match_is_already_gone(self) -> None:
        await self.save(STREAM)
        result = await self.publish_played_result()
        await Match.get_pymongo_collection().delete_one({"_id": self.source.id})

        transport = await self.select_result(result.node_id)
        payload = transport.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(payload["components"][0]["components"][0]["url"], STREAM)
