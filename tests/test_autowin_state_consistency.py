import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from pymongo.errors import OperationFailure

from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.config.presentation import GREEN_COLOR, RED_COLOR
from elo_bot.db import BaseStore, Helper, Match, Player
from elo_bot.features.hosting.start_ui import spectate_button, start_components


from tests._autowin_fixture import AutowinStateMixin
from tests._patch_sites import patch_sites
import elo_bot.extensions.match.base_store as match_base_store_module
import elo_bot.extensions.match.results as match_results_module

class TestAutowinStateConsistency(AutowinStateMixin, unittest.IsolatedAsyncioTestCase):
    def started_message(self, message_id: int, *components) -> MagicMock:
        message = MagicMock(id=message_id, embeds=[ipy.Embed(title="**Match Started**", color=GREEN_COLOR)],
                            components=[ipy.ActionRow(*components)], edit=AsyncMock())
        message.author.id = self.bot.user.id
        return message

    async def test_autowin_ends_the_live_match_messages_and_removes_their_controls(self) -> None:
        # Auto-wins used to leave the thread message and public post on Match Started with working buttons.
        thread_message = self.started_message(501, start_components(self.match, 0, show_clan_select=False)[0]
                                              .components[0])
        public = self.started_message(600, spectate_button("live_spectate|AUTOWIN|1"))
        self.rows[Match][0].update(old_msgs=[501, 501], msg="600", is_war=False)
        ctx = self.context()
        ctx.channel.fetch_message = AsyncMock(return_value=thread_message)
        self.bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=public)))

        await self.invoke(ctx)

        for message in (thread_message, public):
            message.edit.assert_awaited_once()
            edit = message.edit.await_args.kwargs
            self.assertEqual(edit["embeds"][0].title, "**Match Ended**")
            self.assertEqual(edit["embeds"][0].color, RED_COLOR)
            self.assertEqual(edit["components"], [])

    async def test_a_failed_message_edit_keeps_the_autowin_and_tells_the_operator(self) -> None:
        thread_message = self.started_message(501, spectate_button("live_spectate|AUTOWIN|1"))
        thread_message.edit.side_effect = ipy.errors.HTTPException(MagicMock(status=502, reason="Bad Gateway"))
        self.rows[Match][0].update(old_msgs=[501, 501], is_war=False)
        ctx = self.context()
        ctx.channel.fetch_message = AsyncMock(return_value=thread_message)

        with self.assertLogs(level="ERROR"):
            await self.invoke(ctx)

        # The auto-win is durable; the repair retries the messages, and the operator is told.
        self.assertTrue(self.rows[Match][0]["autowin_completed"])
        reply = ctx.send.await_args.args[0]
        self.assertTrue(reply.startswith(str(SUCCESS_EMOJI)))
        self.assertIn("The match messages could not be updated yet. They will be retried.", reply)
        self.schedule.assert_called_once()

    async def test_second_player_failure_retries_without_awarding_the_winner_twice(self) -> None:
        # Given: the winner commits before the loser fails.
        self.fail_player = "222"
        failed = self.context()
        with self.assertRaises(OperationFailure):
            await self.invoke(failed)
        self.invite.assert_not_awaited()
        self.assertEqual(self.elos(), [1005, 1000])
        failed.send.assert_not_awaited()
        # When
        await self.invoke(self.context())
        # Then
        self.assertEqual(self.elos(), [1005, 965])
        self.assertEqual([row["wins"] for row in self.rows[Player]], [7, 7])
        self.assertTrue(self.rows[Player][0]["priority"])

    async def test_autowin_does_not_trigger_invitation_check(self) -> None:
        await self.invoke(self.context())
        self.assertTrue(self.rows[Match][0]["autowin_completed"])
        self.assertTrue(all(str(self.match.id) in row["autowin_receipts"] for row in self.rows[Player]))
        self.invite.assert_not_awaited()

    async def test_concurrent_elo_change_is_preserved_with_the_autowin_award(self) -> None:
        # Given: another result adds 20 Elo after the autowin snapshot is read.
        self.concurrent_elo = True
        # When
        await self.invoke(self.context())
        # Then: both deltas and the corresponding highest Elo are persisted.
        self.assertEqual(self.elos(), [1025, 965])
        self.assertEqual(self.rows[Player][0]["highest_elo"], 1025)

    async def test_retry_cannot_replace_the_persisted_winner_decision(self) -> None:
        # Given: one winner was selected before an interrupted loser write.
        self.fail_player = "222"
        with self.assertRaises(OperationFailure):
            await self.invoke(self.context())
        # When: a retry names the opposite winner.
        ctx = self.context()
        await self.invoke(ctx, winner="222")
        # Then: neither participant receives the conflicting result.
        self.assertEqual(self.elos(), [1005, 1000])
        self.assertFalse(self.rows[Match][0]["is_autowin"])

    async def test_result_claim_between_read_and_autowin_write_prevents_both_awards(self) -> None:
        from elo_bot.features.results.operations import begin_result_operation

        # Given: a result operation claims Mongo after the autowin snapshot was read.
        original_claim = match_results_module.claim_autowin

        async def competing_result(match, *args):
            await begin_result_operation(match.model_copy(deep=True), {
                "player1": "3.100\n3.100\n3.100", "player2": "2.90\n2.90\n2.90",
            })
            return await original_claim(match, *args)

        # When
        with patch('elo_bot.extensions.match.results.claim_autowin', new=competing_result):
            await self.invoke(self.context())
        # Then: the queued result decision exclusively owns the terminal operation.
        self.assertEqual(self.elos(), [1000, 1000])
        self.assertIsNone(self.rows[Match][0]["autowin_winner_id"])

    async def test_published_result_still_allows_an_operator_autowin_correction(self) -> None:
        from elo_bot.db.result_models import MatchResultOperation

        # Given: an ordinary result has completed publishing.
        self.rows[Match][0]["result_operation"] = MatchResultOperation(
            key="recorded", response={}, created_at=1, completed=True, published=True,
        ).model_dump()
        # When
        await self.invoke(self.context())
        # Then: the existing operator correction remains supported.
        self.assertEqual(self.elos(), [1005, 965])

    async def test_cleanup_failure_after_ratings_can_be_completed_on_retry(self) -> None:
        # Given: persisted ratings and flag are followed by a cleanup error.
        self.free_clans.side_effect = [OperationFailure("injected clan cleanup failure"), None]
        with self.assertRaises(OperationFailure):
            await self.invoke(self.context())
        # When
        await self.invoke(self.context())
        # Then: retry completes cleanup without changing ratings again.
        self.assertEqual(self.elos(), [1005, 965])
        self.assertEqual(self.free_clans.await_count, 2)
        self.cleanup.assert_has_awaits([unittest.mock.call("321", "111"), unittest.mock.call("321", "222")])

    async def test_helper_credit_response_loss_does_not_duplicate_points_or_report_early_success(self) -> None:
        # Given: one host credit commits but its acknowledgement is lost.
        self.rows[Match][0].update(is_war=False, hosts=["900", None], times=[1000, None])
        self.fail_helper_after_write = True
        failed = self.context()
        with self.assertRaises(OperationFailure):
            await self.invoke(failed)
        failed.send.assert_not_awaited()
        # When
        await self.invoke(self.context())
        # Then: one host credit and one history entry survive retry.
        self.assertEqual(self.rows[Helper][0]["points"], 3)
        self.assertEqual(len(self.rows[Helper][0]["history"]), 1)

    async def test_completed_and_legacy_autowins_do_not_repeat_terminal_work(self) -> None:
        # Given: a completed transition, then a legacy match with no new receipt fields.
        for completed in (False, True):
            with self.subTest(completed=completed):
                self.rows[Match][0].update(is_autowin=True, autowin_completed=completed)
                if completed:
                    self.rows[Match][0]["autowin_winner_id"] = "111"
                else:
                    for field in list(self.rows[Match][0]):
                        if field.startswith("autowin_"):
                            self.rows[Match][0].pop(field)
                # When
                await self.invoke(self.context())
                # Then
                self.assertEqual(self.elos(), [1000, 1000])
                self.free_clans.assert_not_awaited()
                self.autoqueue.assert_not_awaited()

    async def test_autowin_retains_reserved_bases_and_explains_the_held_slot(self) -> None:
        # Given: an ordinary auto-win has a reservation but no complete saved match results.
        store = BaseStore(clan_tag="#CLAN", slot="Slot 1", reservation_id="HELD", message_id=9001)
        self.rows[Match][0]["participants"][0].update(base_store=store.model_dump(), opponent_bases_stored=True)
        ctx = self.context()
        # When
        with patch_sites(('elo_bot.features.matches.thread_cleanup.clear_match_base_stores', 'elo_bot.extensions.match.results.clear_match_base_stores'), new=AsyncMock()) as clear_stores, \
                patch.object(match_base_store_module.base_store_publication, "mark_store_reserved", new=AsyncMock(return_value=True)):
            await self.invoke(ctx)
        # Then: ratings complete while the slot stays reserved and the public response explains why.
        clear_stores.assert_not_awaited()
        self.assertEqual(self.rows[Match][0]["participants"][0]["base_store"], store.model_dump())
        self.assertTrue(self.rows[Match][0]["participants"][0]["opponent_bases_stored"])
        self.assertEqual(self.elos(), [1005, 965])
        self.assertTrue(self.rows[Match][0]["autowin_completed"])
        self.assertIn("Undo", ctx.send.await_args.args[0])
        public_embed = ctx.channel.send.await_args.kwargs["embed"]
        self.assertIn("remain reserved", public_embed.description)
        self.assertIn("raid weekend", public_embed.description)

    async def test_autowin_retains_a_legacy_stored_flag(self) -> None:
        # Given: an unresolved legacy stored marker still reserves capacity.
        self.rows[Match][0]["participants"][0]["opponent_bases_stored"] = True
        ctx = self.context()
        # When
        with patch_sites(('elo_bot.features.matches.thread_cleanup.clear_match_base_stores', 'elo_bot.extensions.match.results.clear_match_base_stores'), new=AsyncMock()) as clear_stores:
            await self.invoke(ctx)
        # Then
        clear_stores.assert_not_awaited()
        self.assertTrue(self.rows[Match][0]["participants"][0]["opponent_bases_stored"])
        self.assertFalse(self.rows[Match][0]["autowin_completed"])
        self.assertIn("rating changes are saved", ctx.send.await_args.args[0])
        self.assertIn("Undo", ctx.send.await_args.args[0])
        self.rows[Match][0]["participants"][0]["opponent_bases_stored"] = False
        await self.invoke(self.context())
        self.assertEqual(self.elos(), [1005, 965])
        self.assertTrue(self.rows[Match][0]["autowin_completed"])

