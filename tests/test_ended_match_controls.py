import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

import interactions as ipy

from elo_bot.config.presentation import GREEN_COLOR, RED_COLOR
from elo_bot.features.matches.messages import end_thread_match_messages, mark_match_message_aborted
from elo_bot.features.matches.recovery import _repair_match, _repair_message
from elo_bot.db import Match, Participant


class TestEndedMatchControls(unittest.IsolatedAsyncioTestCase):
    async def test_recorded_live_match_recovery_removes_thread_hosting_controls(self) -> None:
        message = SimpleNamespace(id=43, embeds=[ipy.Embed(title="**Match Ended**", color=RED_COLOR)],
                                  components=["hosting controls"], edit=AsyncMock())
        async def history(**_kwargs):
            yield message
        channel = SimpleNamespace(history=history)
        bot = SimpleNamespace(fetch_channel=AsyncMock(return_value=channel))
        match = Match.model_construct(thread="42", old_msgs=[43, None], times=[123, None], is_war=False,
            result_operation=SimpleNamespace(completed=True),
            participants=[Participant(user_id="1"), Participant(user_id="2")])

        await _repair_match(bot, match)

        self.assertEqual(message.edit.await_args.kwargs["components"], [])

    async def test_completed_match_recovery_preserves_existing_controls(self) -> None:
        message = SimpleNamespace(id=43, embeds=[ipy.Embed(title="**Match Started**", description="Updating…")],
                                  components=["original controls"], edit=AsyncMock())
        async def history(**_kwargs):
            yield message
        channel = SimpleNamespace(history=history)
        bot = SimpleNamespace(fetch_channel=AsyncMock(return_value=channel))
        match = Match.model_construct(thread="42", old_msgs=[43, None], times=[123, 123],
            participants=[Participant(user_id="1", result=["3.100"] * 3),
                          Participant(user_id="2", result=["3.100"] * 3)])

        await _repair_match(bot, match)

        payload = message.edit.await_args.kwargs
        self.assertNotIn("components", payload)
        self.assertEqual(payload["embeds"][0]["title"], "**Match Ended**")
        self.assertEqual(payload["embeds"][0]["description"], "")

    async def test_result_summary_recovery_keeps_delete_thread_button(self) -> None:
        message = SimpleNamespace(id=44, embeds=[ipy.Embed(title="**Match has Ended**", description="Results")],
                                  components=["delete thread"], edit=AsyncMock())

        await _repair_message(message, bound=True, ended=True, active=False)

        message.edit.assert_not_awaited()

    async def test_completed_autowin_recovery_ends_the_live_thread_message_and_public_post(self) -> None:
        # An auto-win records no result operation; the repair still counts it as decided.
        def started(message_id, *buttons):
            return SimpleNamespace(id=message_id, embeds=[ipy.Embed(title="**Match Started**")],
                                   components=[ipy.ActionRow(*buttons)], edit=AsyncMock())

        thread_message = started(43, ipy.Button(style=ipy.ButtonStyle.GRAY, label="Store Result",
                                                custom_id="match_result_store|T|0"))
        # The public post of a normal match loses every control, not just Spectate, as a Final's does.
        public = started(50, ipy.Button(style=ipy.ButtonStyle.GRAY, label="Spectate", custom_id="live_spectate|T|1"),
                         ipy.Button(style=ipy.ButtonStyle.GRAY, label="Host", custom_id="match_host|T|0"))

        async def history(**_kwargs):
            yield thread_message
        channel = SimpleNamespace(history=history, fetch_message=AsyncMock(return_value=public))
        bot = SimpleNamespace(fetch_channel=AsyncMock(return_value=channel))
        match = Match.model_construct(thread="42", old_msgs=[43, 43], msg="50", times=[123, None], is_war=False,
                                      autowin_winner_id="1", autowin_completed=True, is_autowin=True,
                                      participants=[Participant(user_id="1"), Participant(user_id="2")])

        await _repair_match(bot, match)

        for message in (thread_message, public):
            edit = message.edit.await_args.kwargs
            self.assertEqual(edit["embeds"][0].title, "**Match Ended**")
            self.assertEqual(edit["components"], [])

    async def test_ended_public_post_recovery_clears_controls_but_keeps_link_buttons(self) -> None:
        # Clearing an ended post's controls keeps its link buttons, such as a Final's Watch.
        watch = ipy.Button(style=ipy.ButtonStyle.LINK, label="Watch", url="https://twitch.tv/x")
        message = SimpleNamespace(id=50, embeds=[ipy.Embed(title="**Match Ended**", color=RED_COLOR)],
                                  components=[ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.GRAY, label="Host",
                                                                       custom_id="match_host|T|0"), watch)],
                                  edit=AsyncMock())

        await _repair_message(message, bound=True, ended=True, active=False, clear_controls=True)

        rows = message.edit.await_args.kwargs["components"]
        self.assertEqual([[button.label for button in row.components] for row in rows], [["Watch"]])


class TestEndThreadMatchMessages(unittest.IsolatedAsyncioTestCase):
    async def test_a_deleted_message_still_in_the_cache_does_not_stop_the_others(self) -> None:
        gone = SimpleNamespace(embeds=[ipy.Embed(title="**Match Started**")], components=[],
                               edit=AsyncMock(side_effect=ipy.errors.NotFound(SimpleNamespace(status=404, reason="Gone"))))
        live = SimpleNamespace(embeds=[ipy.Embed(title="**Match Started**")], components=[], edit=AsyncMock())
        thread = SimpleNamespace(fetch_message=AsyncMock(side_effect=lambda message_id: {1: gone, 2: live}[message_id]))
        match = Match.model_construct(old_msgs=[1, 2], is_war=True)

        await end_thread_match_messages(thread, match)

        self.assertEqual(live.edit.await_args.kwargs["embeds"][0].title, "**Match Ended**")


class TestAbortedMatchMessage(unittest.IsolatedAsyncioTestCase):
    async def test_live_and_war_aborts_share_one_presentation(self) -> None:
        watch = ipy.Button(style=ipy.ButtonStyle.LINK, label="Watch", url="https://twitch.tv/x")
        for public in (True, False):
            with self.subTest(public=public):
                message = SimpleNamespace(
                    embeds=[ipy.Embed(title="**QF1 · Match Started**", description="Live", color=GREEN_COLOR)],
                    components=[ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.RED, label="Abort",
                                                         custom_id="match_abort|T|0"), watch)],
                    edit=AsyncMock())

                await mark_match_message_aborted(message, public=public)

                edit = message.edit.await_args.kwargs
                # A war abort used to drop the Final's node code from the title.
                self.assertEqual(edit["embeds"][0].title, "**QF1 · Match Aborted**")
                self.assertIsNone(edit["embeds"][0].description)
                self.assertEqual(edit["embeds"][0].color, RED_COLOR if public else GREEN_COLOR)
                self.assertEqual([[button.label for button in row.components] for row in edit["components"]],
                                 [["Watch"]])
