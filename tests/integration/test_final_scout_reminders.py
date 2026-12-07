import time
from copy import copy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from pymongo.errors import AutoReconnect

from elo_bot.db import Match
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view, request_cancellation
from elo_bot.features.finals.matches import bind_thread, prepare_match, schedule_final_match
from elo_bot.features.finals.replacement import replace_entrant
from elo_bot.features.finals.scouting import prepare_open_scouting
from tests.integration._final_fixture import FinalScenarioCase


START = 2_000_000_000
OPENS = START - 30 * 60
THREAD = 777
TEXT = "Your match starts in 30 minutes. You can use </match base scout:123> to scout your opponent's bases."


class TestFinalScoutReminders(FinalScenarioCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.final = await confirm_bracket(await self.roster(8), "9")
        self.node = next(node for node in self.final.nodes.values() if "8" in node.contestants)
        self.source = await prepare_match(self.final, self.node.id)
        await self.source.set({"thread": str(THREAD)})
        await bind_thread(self.final, self.source, str(THREAD))
        self.players = [int(player.user_id) for player in self.source.participants]
        self.messages = []
        self.thread = MagicMock(spec=ipy.ThreadChannel, id=THREAD, locked=False)
        self.thread.permissions_for.return_value = ipy.Permissions.VIEW_CHANNEL | ipy.Permissions.READ_MESSAGE_HISTORY
        self.thread.send = AsyncMock(side_effect=self.post)
        self.thread.fetch_messages = AsyncMock(side_effect=lambda **_: list(self.messages))
        self.thread.history.side_effect = self.history
        with patch.object(MatchCommands.match_base_scout, "extension", ipy.Extension(MagicMock())):
            self.bot = self.client_for_thread()
        async def current_match(*_, **__):
            return await Match.get(self.source.id)

        self.enterContext(patch("elo_bot.features.finals.scouting.choose_bases",
                                new=AsyncMock(side_effect=current_match)))

    def client_for_thread(self, command_id=123):
        bot = MagicMock(user=MagicMock(id=42), fetch_user=AsyncMock(side_effect=lambda user: MagicMock(id=user)))
        bot.fetch_channel = AsyncMock(side_effect=lambda channel_id, **_: {THREAD: self.thread}[int(channel_id)])
        command = copy(MatchCommands.match_base_scout)
        command.cmd_id = {**command.cmd_id, ipy.GLOBAL_SCOPE: command_id}
        bot.interactions_by_scope = {ipy.GLOBAL_SCOPE: {command.resolved_name: command}}
        bot.mention_command.side_effect = lambda name: ipy.Client.mention_command(bot, name)
        return bot

    async def post(self, content, *, nonce, **_):
        created_at = datetime.fromtimestamp(time.time(), timezone.utc)
        message = MagicMock(id=int(ipy.Snowflake.from_datetime(created_at)) + len(self.messages),
                            nonce=nonce, content=content, author=MagicMock(id=42), created_at=created_at)
        self.messages.append(message)
        return message

    async def history(self, *, after, **_):
        for message in self.messages:
            if message.id > after:
                yield message

    async def sweep(self, at, bot=None):
        with patch("time.time", return_value=at):
            await prepare_open_scouting(bot or self.bot)

    @staticmethod
    def notice_text(players):
        return "\n".join([*(f"<@{user}>" for user in players), TEXT])

    def assert_notice(self, delivered, players):
        self.assertEqual(delivered.args, (self.notice_text(players),))
        self.assertEqual(delivered.kwargs["allowed_mentions"].to_dict(), {"users": players, "replied_user": False})

    async def test_live_reminder_pings_both_at_opening_and_only_once_after_restart(self):
        self.source = await schedule_final_match(self.source, START)
        await self.sweep(OPENS - 1)
        self.thread.send.assert_not_awaited()

        await self.sweep(OPENS)
        await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_awaited_once()
        self.assert_notice(self.thread.send.await_args, self.players)

    async def test_war_reminders_are_once_per_distinct_current_time(self):
        self.source = await schedule_final_match(self.source, START, player=0)
        self.source = await schedule_final_match(self.source, START, player=1)
        await self.sweep(OPENS)
        self.assertEqual(len(self.messages), 1)

        self.source = await schedule_final_match(self.source, START + 600, player=1)
        await self.sweep(OPENS + 599)
        self.assertEqual(len(self.messages), 1)
        await self.sweep(OPENS + 600)
        self.assertEqual(len(self.messages), 2)
        for delivered in self.thread.send.await_args_list:
            self.assert_notice(delivered, self.players)

    async def test_reschedule_during_thread_lookup_does_not_send_old_reminder(self):
        self.source = await schedule_final_match(self.source, START)

        async def reschedule(*_, **__):
            self.source = await schedule_final_match(self.source, START + 600)
            return self.thread

        with patch.object(self.bot, "fetch_channel", new=AsyncMock(side_effect=reschedule)):
            await self.sweep(OPENS)
        self.thread.send.assert_not_awaited()
        await self.sweep(OPENS + 600)
        self.thread.send.assert_awaited_once()

    async def test_cancellation_during_thread_lookup_does_not_send_while_edition_is_active(self):
        self.source = await schedule_final_match(self.source, START)

        async def cancel(*_, **__):
            await request_cancellation(await final_for_view(), "Fixture cancelled")
            return self.thread

        with patch.object(self.bot, "fetch_channel", new=AsyncMock(side_effect=cancel)):
            await self.sweep(OPENS)
        final = await final_for_view()
        self.assertEqual((final.active, final.state), (True, "CANCELLING"))
        await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_not_awaited()

    async def test_aborted_side_stays_silent_until_rescheduled_and_old_windows_expire(self):
        self.source = await schedule_final_match(self.source, START, player=0)
        await self.source.set({"times.0": None, "final_scouting_paused_sides": [0]})
        await self.sweep(OPENS)
        self.thread.send.assert_not_awaited()

        self.source = await schedule_final_match(await Match.get(self.source.id), START + 600, player=0)
        await self.sweep(OPENS + 600)
        self.thread.send.assert_awaited_once()

        self.source = await schedule_final_match(self.source, START + 1200, player=1)
        await self.sweep(START + 1199, self.client_for_thread())
        self.thread.send.assert_awaited_once()

    async def test_replacement_at_same_time_pings_current_players(self):
        self.source = await schedule_final_match(self.source, START)
        await self.sweep(OPENS)
        await replace_entrant(await final_for_view(), "8", "9", "Player 9")
        await self.sweep(OPENS + 30)

        survivor = next(user for user in self.players if user != 8)
        self.assertEqual(len(self.messages), 2)
        self.assert_notice(self.thread.send.await_args, [9 if user == 8 else survivor for user in self.players])

    async def test_accepted_send_with_failed_receipt_is_not_sent_again_after_restart(self):
        self.source = await schedule_final_match(self.source, START)
        collection = Match.get_pymongo_collection()
        update = collection.update_one
        failures = []

        async def fail_after_send(*args, **kwargs):
            if self.messages and not failures:
                failures.append(True)
                raise AutoReconnect("simulated failure saving Discord's message ID")
            return await update(*args, **kwargs)

        with patch.object(collection, "update_one", new=AsyncMock(side_effect=fail_after_send)):
            with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
                await self.sweep(OPENS)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(failures, [True])

        await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_awaited_once()
        self.assertEqual(len(self.messages), 1)
        self.thread.history.reset_mock()
        await self.sweep(OPENS + 60, self.client_for_thread())
        self.thread.history.assert_not_called()

    async def test_accepted_send_with_nonce_missing_from_history_is_not_replayed(self):
        self.source = await schedule_final_match(self.source, START)

        async def unconfirmed(*args, **kwargs):
            message = await self.post(*args, **kwargs)
            message.nonce = None
            raise TimeoutError("simulated lost Discord response")

        self.thread.send.side_effect = unconfirmed
        with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
            await self.sweep(OPENS)
        self.thread.send.side_effect = self.post
        await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_awaited_once()
        self.assertEqual(len(self.messages), 1)
        self.thread.history.reset_mock()
        await self.sweep(OPENS + 60, self.client_for_thread())
        self.thread.history.assert_not_called()

    async def test_recovery_does_not_repeat_a_ping_when_the_command_id_changes(self):
        self.source = await schedule_final_match(self.source, START)

        async def unconfirmed(*args, **kwargs):
            message = await self.post(*args, **kwargs)
            message.nonce = None
            raise TimeoutError("simulated lost Discord response")

        self.thread.send.side_effect = unconfirmed
        with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
            await self.sweep(OPENS)
        self.thread.send.side_effect = self.post
        restarted_bot = self.client_for_thread(command_id=456)
        self.assertEqual(self.bot.mention_command("match base scout"), "</match base scout:123>")
        self.assertEqual(restarted_bot.mention_command("match base scout"), "</match base scout:456>")
        await self.sweep(OPENS + 30, restarted_bot)
        self.thread.send.assert_awaited_once()
        self.assertEqual(len(self.messages), 1)

    async def interrupt_after_claim(self):
        collection = Match.get_pymongo_collection()
        update = collection.update_one

        async def disconnect(*args, **kwargs):
            await update(*args, **kwargs)
            raise AutoReconnect("simulated process loss after committing claim and before starting Discord request")

        with patch.object(collection, "update_one", new=AsyncMock(side_effect=disconnect)):
            with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
                await self.sweep(OPENS)
        self.thread.send.assert_not_awaited()

    async def test_restart_sends_after_claim_committed_without_a_send(self):
        self.source = await schedule_final_match(self.source, START)
        await self.interrupt_after_claim()
        # A previous reminder with identical copy is not evidence this claim sent.
        with patch("time.time", return_value=OPENS - 30):
            await self.post(self.notice_text(self.players), nonce=None)

        await self.sweep(OPENS + 30, self.client_for_thread())
        await self.sweep(OPENS + 60, self.client_for_thread())
        self.thread.send.assert_awaited_once()
        self.assert_notice(self.thread.send.await_args, self.players)

    async def test_recovery_waits_for_available_history_before_sending(self):
        self.source = await schedule_final_match(self.source, START)
        await self.interrupt_after_claim()

        self.thread.permissions_for.return_value = ipy.Permissions.VIEW_CHANNEL
        with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
            await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_not_awaited()
        self.thread.permissions_for.return_value |= ipy.Permissions.READ_MESSAGE_HISTORY
        with patch.object(self.thread, "history", side_effect=TimeoutError("history unavailable")):
            with self.assertLogs("elo_bot.features.finals.scouting", level="ERROR"):
                await self.sweep(OPENS + 60, self.client_for_thread())
        self.thread.send.assert_not_awaited()
        await self.sweep(OPENS + 90, self.client_for_thread())
        self.thread.send.assert_awaited_once()

    async def test_reschedule_during_history_recovery_fences_the_old_claim(self):
        self.source = await schedule_final_match(self.source, START)
        await self.interrupt_after_claim()

        async def reschedule(**kwargs):
            self.source = await schedule_final_match(self.source, START + 600)
            async for message in self.history(**kwargs):
                yield message

        with patch.object(self.thread, "history", side_effect=reschedule):
            await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_not_awaited()
        self.assertEqual((await Match.get(self.source.id)).scheduled_times, [START + 600] * 2)
        await self.sweep(OPENS + 600)
        self.thread.send.assert_awaited_once()

    async def test_cancellation_during_history_recovery_fences_the_claim(self):
        self.source = await schedule_final_match(self.source, START)
        await self.interrupt_after_claim()

        async def cancel(**kwargs):
            await request_cancellation(await final_for_view(), "Fixture cancelled during history lookup")
            async for message in self.history(**kwargs):
                yield message

        with patch.object(self.thread, "history", side_effect=cancel):
            await self.sweep(OPENS + 30, self.client_for_thread())
        self.thread.send.assert_not_awaited()
        self.assertEqual((await final_for_view()).state, "CANCELLING")

    async def test_cancellation_after_claim_commit_prevents_send(self):
        self.source = await schedule_final_match(self.source, START)
        collection = Match.get_pymongo_collection()
        update = collection.update_one
        cancelled = False

        async def cancel_after_commit(*args, **kwargs):
            nonlocal cancelled
            result = await update(*args, **kwargs)
            if not cancelled:
                cancelled = True
                await request_cancellation(await final_for_view(), "Fixture cancelled after claim")
            return result

        with patch.object(collection, "update_one", new=AsyncMock(side_effect=cancel_after_commit)):
            await self.sweep(OPENS)
        self.thread.send.assert_not_awaited()
        self.assertEqual((await final_for_view()).state, "CANCELLING")

    async def test_history_delayed_past_window_does_not_send(self):
        self.source = await schedule_final_match(self.source, START)
        await self.interrupt_after_claim()

        with patch("time.time", return_value=OPENS + 30) as clock:
            async def delayed_history(**kwargs):
                clock.return_value = OPENS + 120
                async for message in self.history(**kwargs):
                    yield message

            with patch.object(self.thread, "history", side_effect=delayed_history):
                await prepare_open_scouting(self.client_for_thread())
        self.thread.send.assert_not_awaited()
