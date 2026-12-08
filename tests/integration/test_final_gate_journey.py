import asyncio  # noqa: ANYIO_OK - awaits the detached thread rename
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db import BaseStore, Match, Season
from elo_bot.db.final_models import FinalPrediction
from elo_bot.db.token_models import FinalBettingMarket, TokenLedgerEntry, TokenWallet
from elo_bot.features.finals.hosting import accept_final_start
from elo_bot.features.finals.lifecycle import final_for_view
from elo_bot.features.finals.matches import schedule_final_match
from elo_bot.features.tokens.bets import BetAction, apply_bet
from elo_bot.discord.channel_edits import _PENDING_CHANNEL_NAME_EDITS
from tests.integration._final_ui_fixture import FinalUICase, round_select


class TestFinalGateJourney(FinalUICase):
    async def setup_bracket(self):
        start = self.context()
        await self.cog.final_start.callback.func(self.cog, start)
        self.final = await final_for_view()
        self.channel.__class__ = ipy.GuildText
        dm = MagicMock(spec=ipy.DM, id=78, send=self.channel.send, fetch_message=self.channel.fetch_message,
                       fetch_messages=self.channel.fetch_messages)
        self.bot.cache.fetch_dm_channel = AsyncMock(return_value=dm)
        self.match_threads = {}
        self.bot.fetch_channel.side_effect = lambda channel_id, **_: (
            dm if channel_id == dm.id else self.match_threads.get(int(channel_id), self.channel))
        dashboard = self.context()
        await self.cog.final_dashboard.callback.func(self.cog, dashboard)
        add = self.context(component=True)
        add.custom_id = next(button.custom_id for row in dashboard.send.await_args.kwargs["components"]
                             for button in row.components if button.label == "Add")
        await self.cog.final_roster_open.callback.func(self.cog, add)
        added = self.context(component=True)
        added.custom_id = add.send_modal.await_args.args[0].custom_id
        added.guild.fetch_member = AsyncMock(side_effect=lambda user: MagicMock(
            id=int(user), display_name=f"Player {user}", has_role=MagicMock(return_value=False)))
        await self.cog.final_roster_submit.callback.func(self.cog, added, players=[str(user) for user in range(1, 9)])
        self.assertTrue(added.edit_origin.await_args.kwargs["content"].startswith(str(SUCCESS_EMOJI)))
        lineup = self.context(component=True)
        lineup.custom_id = added.edit_origin.await_args.kwargs["components"][0].components[0].custom_id
        await self.cog.final_dashboard_action.callback.func(self.cog, lineup)
        editor = await self.press_dashboard(self.cog, self.context(component=True), "bracket")
        swap = self.context(component=True)
        swap.custom_id = editor["components"][0].components[0].custom_id
        swap.values = ["QF1:0", "QF2:0"]
        await self.cog.final_pairing_action.callback.func(self.cog, swap)
        reset = self.context(component=True)
        reset.custom_id = swap.edit_origin.await_args.kwargs["components"][1].components[0].custom_id
        await self.cog.final_pairing_action.callback.func(self.cog, reset)
        confirm = self.context(component=True)
        confirm.custom_id = reset.edit_origin.await_args.kwargs["components"][1].components[1].custom_id
        await self.cog.final_pairing_action.callback.func(self.cog, confirm)
        self.final = await final_for_view()
        self.assertEqual(self.final.entrant_ids, [str(user) for user in range(1, 9)])
        self.assertEqual(self.final.nodes["QF1"].contestants, ["1", "8"])
        self.assertTrue(confirm.edit_origin.await_args.kwargs["content"].startswith(str(SUCCESS_EMOJI)))
        self.assertIsNotNone(self.final.bracket_message_id)

    async def record_result(self, node_id):
        edition = await final_for_view()
        source = await Match.get(edition.nodes[node_id].match_id)
        if not all(source.scheduled_times):
            source = await schedule_final_match(source, int(time.time()) + 3600, player=0)
            await schedule_final_match(source, int(time.time()) + 7200, player=1)
        opened = self.context()
        opened.channel.id = int(source.thread)
        await self.cog.final_match_result.callback.func(self.cog, opened)
        modal = self.context()
        modal.custom_id = opened.send_modal.await_args.args[0].custom_id
        await self.cog.final_result_modal.callback.func(self.cog, modal, player1="\n".join(["3.100"] * 7),
            player2="\n".join(["2.80"] * 7))
        confirm = self.context(component=True)
        confirm.custom_id = modal.send.await_args.kwargs["components"][-1].components[1].custom_id
        await self.cog.final_result_confirmation.callback.func(self.cog, confirm)
        self.assertEqual(confirm.edit_origin.await_args.kwargs["components"], [])
        # Submitting ends the match, so its thread turns 🔴 like a normal match's.
        await asyncio.gather(*_PENDING_CHANNEL_NAME_EDITS)
        self.assertTrue(self.match_threads[int(source.thread)].name.startswith("🔴 "))
        return confirm

    async def test_complete_final_then_cancel_a_second_final_through_current_callbacks(self):
        self.bot.http.request = AsyncMock(return_value={})
        await self.final.delete()
        await self.setup_bracket()
        print("GATE_JOURNEY setup/editor/reset/confirm: BRACKET_READY, bracket published")
        await self.press_dashboard(self.cog, self.context(component=True), "open")
        edition = await final_for_view()
        predict = self.context(component=True)
        bracket = self.posts[edition.bracket_message_id]
        predict.custom_id = (bracket.edit.await_args.kwargs if bracket.edit.await_args else bracket.payload)["components"][0].components[0].custom_id
        self.assertEqual(predict.custom_id, f"finalpredict|{edition.id}")
        await self.cog.final_prediction_open.callback.func(self.cog, predict)
        payload = predict.send.await_args.kwargs["components"]
        picks = {}
        for count in (4, 2, 1, 0):
            for _ in range(count):
                controls = [control for row in payload for control in row.to_dict()["components"]]
                menu = next(control for control in controls if control["type"] == 3
                            and not any(option.get("default") for option in control["options"]))
                action = self.context(component=True)
                action.custom_id = menu["custom_id"]
                action.values = [menu["options"][0]["value"]]
                picks[action.custom_id.split("|")[-1]] = action.values[0]
                await self.cog.final_prediction_action.callback.func(self.cog, action)
                payload = action.edit.await_args.kwargs["components"]
            controls = [control for row in payload for control in row.to_dict()["components"]]
            button = next(control for control in controls if control["type"] == 2
                          and f"|{'next' if count else 'submit'}|" in control["custom_id"])
            action = self.context(component=True)
            action.custom_id = button["custom_id"]
            await self.cog.final_prediction_action.callback.func(self.cog, action)
            payload = action.edit.await_args.kwargs["components"]
        prediction = await FinalPrediction.get(f"{self.final.id}:9")
        self.assertEqual(prediction.submitted, picks)
        self.assertEqual(len(picks), 7)
        print("GATE_JOURNEY predictions: seven picks submitted through public panel and wizard")
        next_thread = 1000

        async def create_thread(bot, token):
            nonlocal next_thread
            source = await Match.find_one({"token": token})
            next_thread += 1
            await source.set({"thread": str(next_thread)})
            thread = MagicMock(spec=ipy.GuildPrivateThread, id=next_thread, owner_id=bot.user.id,
                               parent_id=source.routing_channel_id, archived=False, locked=False)
            for name in ("guild", "send", "fetch_message", "fetch_messages"):
                setattr(thread, name, getattr(self.channel, name))

            thread.name = f"🟢 Final match {next_thread}"

            async def archive(*, archived=None, locked=None, name=None):
                if name is not None:
                    thread.name = name
                else:
                    thread.archived, thread.locked = archived, locked
                return thread

            thread.edit = AsyncMock(side_effect=archive)
            self.match_threads[next_thread] = thread
            return source.thread

        with patch("elo_bot.extensions.final.rounds.lifecycle_module.confirm_match", new=AsyncMock(side_effect=create_thread)):
            await self.press_dashboard(self.cog, self.context(component=True), "round")
            # The first round follows the freshly posted bracket, so it is not posted again.
            self.assertIsNone((await final_for_view()).bracket_reposted_round)
            market = await FinalBettingMarket.find_one({"final_id": str(self.final.id), "node_id": "QF1"})
            bet = self.context(component=True)
            menu = round_select((await self.betting_message()).payload)
            bet.custom_id = menu.custom_id
            bet.values = [market.id]
            await self.cog.bet_round_open.callback.func(self.cog, bet)
            self.assertTrue(bet.send.await_args.kwargs["ephemeral"])
            self.assertEqual((await TokenWallet.get("9")).balance, 5000)
            choose = self.context(component=True)
            choose.custom_id = bet.send.await_args.kwargs["components"][0].custom_id
            await self.cog.bet_choose.callback.func(self.cog, choose)
            modal, client = self.library_context(choose.send_modal.await_args.args[0].custom_id, modal=True)
            await self.cog.bet_amount.callback.func(self.cog, modal, amount="1000")
            confirm = self.context(component=True)
            confirm.custom_id = client.http.edit_interaction_message.await_args.args[0]["components"][0]["components"][0]["custom_id"]
            await self.cog.bet_confirm.callback.func(self.cog, confirm)
            self.assertEqual((await TokenWallet.get("9")).balance, 4000)
            print("GATE_JOURNEY round/bet/modal/review/receipt: one round board, 1000 escrowed")
            await self.press_dashboard(self.cog, self.context(component=True), "close")
            source = await Match.get((await final_for_view()).nodes["QF1"].match_id)
            source = await schedule_final_match(source, int(time.time()) + 3600, player=0)
            source = await schedule_final_match(source, int(time.time()) + 7200, player=1)
            await accept_final_start(source, "9")
            self.assertEqual((await FinalBettingMarket.get(market.id)).state, "CLOSED")
            print("GATE_JOURNEY accepted hosting: predictions closed, QF1 market closed")
            wrong_channel = self.context()
            wrong_channel.channel.id = 999
            await self.cog.final_match_result.callback.func(self.cog, wrong_channel)
            wrong_channel.send_modal.assert_not_awaited()
            self.assertTrue(wrong_channel.send.await_args.kwargs["ephemeral"])

            tie = self.context()
            tie.channel.id = int(source.thread)
            await self.cog.final_match_result.callback.func(self.cog, tie)
            tied = self.context()
            tied.custom_id = tie.send_modal.await_args.args[0].custom_id
            await self.cog.final_result_modal.callback.func(self.cog, tied, player1="\n".join(["3.100"] * 7),
                                                           player2="\n".join(["3.100"] * 7))
            self.assertIn(str(ERROR_EMOJI), str(tied.send.await_args))
            self.assertIsNone((await final_for_view()).nodes["QF1"].result_id)
            await self.record_result("QF1")
            self.assertEqual((await FinalBettingMarket.get(market.id)).state, "PAID")
            await self.record_result("QF2")
            print("GATE_JOURNEY refused tie/results: QF1 and QF2 decided, QF1 payout committed")

            async def start(expected: str) -> None:
                started = await self.press_dashboard(self.cog, self.context(component=True), "round")
                self.assertTrue(started["content"].startswith(f"{SUCCESS_EMOJI} {expected} started."))

            # SF1's players are known while QF3 and QF4 are still played, so it starts on its own. Its betting
            # board opens, but the bracket waits for the whole round before it is posted again.
            bracket = (await final_for_view()).bracket_message_id
            await start("SF1")
            early = await final_for_view()
            self.assertTrue(early.nodes["SF1"].thread_id)
            self.assertIsNone(early.nodes["SF2"].thread_id)
            self.assertEqual((early.bracket_message_id, early.bracket_reposted_round), (bracket, None))
            first_board = self.posts[early.betting_posts["Semifinals"].message_id]
            for node in ("QF3", "QF4"):
                await self.record_result(node)
            for round_name, label, nodes in (("Semifinals", "SF2", ("SF1", "SF2")), ("Final", "Final", ("F1",))):
                before = await final_for_view()
                old_bracket = self.posts[before.bracket_message_id]
                await start(label)
                # The round's last match started: the bracket is posted again, then its betting board below it.
                current = await final_for_view()
                self.assertEqual(current.bracket_reposted_round, round_name)
                self.assertNotEqual(current.bracket_message_id, before.bracket_message_id)
                old_bracket.delete.assert_awaited_once()
                self.posts[current.bracket_message_id].pin.assert_awaited_once()
                self.assertLess(int(current.bracket_message_id),
                                int(current.betting_posts[round_name].message_id))
                if round_name == "Semifinals":
                    first_board.delete.assert_awaited_once()
                for node in nodes:
                    await self.record_result(node)
            self.assertEqual((await final_for_view()).champion, "1")
            prompt = await self.press_dashboard(self.cog, self.context(component=True), "end")
            end = self.context(component=True)
            end.custom_id = prompt["components"][0].custom_id
            await self.cog.final_management_confirmation.callback.func(self.cog, end)
            completed = await final_for_view()
            self.assertEqual((completed.state, completed.active), ("COMPLETED", False))
            awards = await TokenLedgerEntry.find({"wallet_id": "9", "kind": "prediction_reward"}).to_list()
            self.assertEqual([award.amount for award in awards], [3500])
            self.assertEqual((await TokenWallet.get("9")).balance, 8500)
            print("FINAL_PREDICTION_CLOSURE", json.dumps({
                "response": end.edit_origin.await_args.kwargs["content"],
                "awards": [award.model_dump(mode="json") for award in awards],
                "wallet_balance": 8500,
            }))
            print("GATE_JOURNEY Semifinals/Final/champion/end: COMPLETED, champion 1")
            await Season(season_number=7, start=2, end=3, players=self.archive.players).insert()
            await self.setup_bracket()
            await self.press_dashboard(self.cog, self.context(component=True), "round")
            source = await Match.get((await final_for_view()).nodes["QF1"].match_id)
            store = BaseStore(clan_tag="#OWNED", slot="Slot 1", reservation_id="a" * 16, ready=True)
            await source.set({"participants.0.base_store": store.model_dump()})
            market = await FinalBettingMarket.find_one({"final_id": str(self.final.id), "node_id": "QF1"})
            await apply_bet(BetAction(market_id=market.id, user_id="9", contestant="1", amount=500,
                                     expected_version=0, action_key="second-final-stake"))
            self.assertEqual((await TokenWallet.get("9")).balance, 8000)
            prompt = self.context()
            await self.cog.final_cancel.callback.func(self.cog, prompt, reason="Fixture mid-round cancellation")
            cancel = self.context(component=True)
            cancel.custom_id = prompt.send.await_args.kwargs["components"][0].custom_id
            cancel.message.embeds = [prompt.send.await_args.kwargs["embed"]]
            await self.cog.final_management_confirmation.callback.func(self.cog, cancel)
            cancelled = await final_for_view()
            self.assertEqual((cancelled.state, cancelled.active), ("CANCELLED", False))
            self.assertEqual((await Match.get(source.id)).participants[0].base_store, store)
            self.assertEqual((await TokenWallet.get("9")).balance, 8500)
            self.assertEqual({market.state for market in await FinalBettingMarket.find(
                {"final_id": str(cancelled.id)}).to_list()}, {"REFUNDED"})
            self.assertEqual(cancel.edit_origin.await_args.kwargs["components"][0].custom_id,
                             f"finalthreads|{cancelled.id}|9")
            print("GATE_JOURNEY second Final: CANCELLED, four markets refunded, reservation retained")
