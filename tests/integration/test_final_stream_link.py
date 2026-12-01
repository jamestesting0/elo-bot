from unittest.mock import AsyncMock, MagicMock

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.db import Match
from elo_bot.features.finals.announcement_board import attach_scoreboard
from elo_bot.features.finals.bracket_ui import bracket_controls
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view
from elo_bot.features.finals.matches import bind_thread, prepare_match
from elo_bot.features.hosting.start_ui import spectate_button
from elo_bot.features.matches.messages import (
    MatchMessageState, mark_match_message_ended, publish_match_message,
)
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
