import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.emojis import LIVE_EMOJI, LOSS_EMOJI, STAR_EMOJI, TOKEN_EMOJI, WIN_EMOJI
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalMatchResult, FinalResultSnapshot
from elo_bot.db.token_models import FinalBettingMarket
from elo_bot.discord.embeds import v2_footer_text
from elo_bot.features.finals.bracket import automatic_pairs, build_bracket
from elo_bot.features.finals.bracket_ui import bracket_controls, bracket_embed
from elo_bot.features.finals.labels import NO_ACTIVITY, PairingActivity
from elo_bot.features.finals.publication import bracket_signature
from elo_bot.features.finals.result_ui import score_embed
from elo_bot.features.tokens.presentation import market_pool_lines, pool_shares
from elo_bot.features.tokens.round_betting import round_betting_components


class TestFinalPresentation(unittest.IsolatedAsyncioTestCase):
    def edition(self):
        final = EloFinal.model_construct(id=PydanticObjectId(), season_number=7, entrant_ids=[str(i) for i in range(5)],
            player_nicknames={str(i): f"Player {i}" for i in range(5)})
        final.nodes = build_bracket(final, automatic_pairs(final))
        return final

    async def test_public_bracket_groups_rounds_and_never_links_private_threads(self):
        final = self.edition()
        node = final.nodes["QF2"]
        node.thread_id = "123456"
        node.state = "PLAYING"
        final.nodes["SF1"].state = "READY"
        final.nodes["SF1"].scheduled_times = [2000000000, 2000000000]
        embed = bracket_embed(final, {str(i): f"User {i}" for i in range(5)})
        self.assertEqual(len(embed.fields), 3)
        self.assertEqual([field.value.count("`QF") for field in embed.fields], [4, 0, 0])
        text = "\n".join(field.value for field in embed.fields)
        self.assertNotIn("<#", text)
        self.assertNotIn(node.state, text)
        self.assertIn("<t:2000000000:F>", text)
        self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))

    def full_edition(self):
        final = EloFinal.model_construct(id=PydanticObjectId(), season_number=7, entrant_ids=[str(i) for i in range(8)],
            player_nicknames={str(i): f"Player {i}" for i in range(8)})
        final.nodes = build_bracket(final, automatic_pairs(final))
        return final

    def decide(self, final, node_id):
        node = final.nodes[node_id]
        node.winner, node.result_id, node.state, node.thread_id = node.contestants[1], "saved", "DECIDED", "1"
        return FinalMatchResult.model_construct(id="saved", snapshot=FinalResultSnapshot(
            contestants=node.contestants, winner=node.contestants[1],
            scores={node.contestants[0]: ["2.80"] * 7, node.contestants[1]: ["3.100"] * 7}))

    def statuses(self, final):
        final.nodes["QF2"].state, final.nodes["QF2"].thread_id = "PLAYING", "2"
        final.nodes["QF2"].scheduled_times = [1900000000, 1900000000]
        final.nodes["QF3"].thread_id, final.nodes["QF3"].scheduled_times = "3", [1950000000, 1960000000]
        final.nodes["QF4"].thread_id, final.nodes["QF4"].scheduled_times = "4", [2000000000, 2000000000]
        return PairingActivity(live=frozenset({"QF2"}), war=frozenset({"QF3"}))

    async def test_bracket_rows_show_live_war_style_and_ended_matches(self):
        final = self.full_edition()
        self.decide(final, "QF1")
        activity = self.statuses(final)
        names = {str(i): f"User {i}" for i in range(8)}
        rows = bracket_embed(final, names, activity=activity).fields[0].value.splitlines()
        winner, loser = final.nodes["QF1"].contestants[1], final.nodes["QF1"].contestants[0]
        self.assertTrue(rows[0].startswith("`QF1` "))
        self.assertIn(f"User {winner} {WIN_EMOJI}", rows[0])
        self.assertIn(f"User {loser} {LOSS_EMOJI}", rows[0])
        self.assertTrue(rows[0].endswith(" · Ended"))
        self.assertTrue(rows[1].endswith(f" · {LIVE_EMOJI} Live"))
        self.assertTrue(rows[2].endswith(" · War-style"))
        self.assertNotIn("<t:", rows[2])
        self.assertTrue(rows[3].endswith(" · <t:2000000000:F>"))

    async def test_cancelled_final_shows_results_but_no_pending_status(self):
        final = self.full_edition()
        self.decide(final, "QF1")
        activity = self.statuses(final)
        final.state = "CANCELLED"
        rows = bracket_embed(final, activity=activity).fields[0].value.splitlines()
        self.assertTrue(rows[0].endswith(" · Ended"))
        for row in rows[1:]:
            self.assertNotIn(" · ", row)

    async def test_aborted_live_match_shows_its_schedule_again(self):
        final = self.full_edition()
        self.statuses(final)
        row = bracket_embed(final, activity=PairingActivity(war=frozenset({"QF3"}))).fields[0].value.splitlines()[1]
        self.assertTrue(row.endswith(" · <t:1900000000:F>"))
        self.assertNotIn("Live", row)

    async def test_match_select_lists_every_pairing_with_its_status(self):
        final = self.full_edition()
        result = self.decide(final, "QF1")
        activity = self.statuses(final)
        final.nodes["SF1"].contestants = [final.nodes["QF1"].winner, None]
        query = MagicMock(to_list=AsyncMock(return_value=[result]))
        with patch.object(FinalMatchResult, "find", return_value=query):
            controls = await bracket_controls(final, activity)
        menu = controls[0].components[0]
        self.assertEqual(menu.custom_id, f"finalmatch|{final.id}")
        self.assertEqual(menu.placeholder, "🔍 View a match")
        qf1 = final.nodes["QF1"].contestants
        self.assertEqual([(option.value, option.label, option.description) for option in menu.options], [
            ("QF1", f"QF1 · Player {qf1[0]} vs. Player {qf1[1]} (Winner)", "Ended · 14⭐ 560% — 21⭐ 700%"),
            ("QF2", "QF2 · " + " vs. ".join(f"Player {user}" for user in final.nodes["QF2"].contestants), "Live now"),
            ("QF3", "QF3 · " + " vs. ".join(f"Player {user}" for user in final.nodes["QF3"].contestants), "War-style"),
            ("QF4", "QF4 · " + " vs. ".join(f"Player {user}" for user in final.nodes["QF4"].contestants), "Scheduled"),
        ])
        self.assertTrue(all(option.emoji is None for option in menu.options))
        final.nodes["QF4"].scheduled_times = [None, None]
        final.nodes["QF2"].thread_id = None
        with patch.object(FinalMatchResult, "find", return_value=query):
            options = (await bracket_controls(final))[0].components[0].options
        # QF2 has no match thread yet, so its round has not started and it is not listed.
        self.assertEqual([(option.value, option.description) for option in options[1:]],
                         [("QF3", "Scheduled"), ("QF4", "Not scheduled")])
        final.state = "CANCELLED"
        with patch.object(FinalMatchResult, "find", return_value=query):
            options = (await bracket_controls(final))[0].components[0].options
        self.assertEqual([option.value for option in options], ["QF1"])
        self.assertEqual(await bracket_controls(self.full_edition()), [])

    async def test_match_select_lists_the_newest_round_first(self):
        final = self.full_edition()
        results = [self.decide(final, node_id) for node_id in ("QF1", "QF2")]
        self.statuses(final)
        semifinal = final.nodes["SF1"]
        semifinal.contestants = [final.nodes["QF1"].winner, final.nodes["QF2"].winner]
        semifinal.thread_id = "5"
        with patch.object(FinalMatchResult, "find", return_value=MagicMock(to_list=AsyncMock(return_value=results))):
            options = (await bracket_controls(final))[0].components[0].options
        # The semifinal just started, so people look for it first; each round keeps its bracket order.
        self.assertEqual([option.value for option in options], ["SF1", "QF1", "QF2", "QF3", "QF4"])

    async def test_predict_button_sits_below_the_match_select(self):
        final = self.full_edition()
        final.active, final.prediction_state = True, "OPEN"
        self.statuses(final)
        controls = await bracket_controls(final)
        self.assertEqual([row.components[0].custom_id for row in controls],
                         [f"finalmatch|{final.id}", f"finalpredict|{final.id}"])

    async def test_forfeit_option_names_the_winner_without_scores(self):
        final = self.full_edition()
        result = self.decide(final, "QF1")
        result.snapshot.outcome = "Forfeit"
        with patch.object(FinalMatchResult, "find", return_value=MagicMock(to_list=AsyncMock(return_value=[result]))):
            option = (await bracket_controls(final))[0].components[0].options[0]
        self.assertTrue(option.label.endswith("(Winner)"))
        self.assertEqual(option.description, "Forfeit")

    async def test_bracket_signature_changes_when_a_match_goes_live_or_is_aborted(self):
        final = self.full_edition()
        live = await bracket_signature(final, 0, PairingActivity(live=frozenset({"QF2"})))
        idle = await bracket_signature(final, 0, NO_ACTIVITY)
        self.assertNotEqual(live, idle)
        self.assertEqual(idle, await bracket_signature(final, 0, PairingActivity()))

    async def test_played_and_forfeit_results_show_only_applicable_scores(self):
        final = self.edition()
        for outcome, winner in (("Played", "4"), ("Forfeit", "4")):
            with self.subTest(outcome=outcome, winner=winner):
                snapshot = FinalResultSnapshot(contestants=["3", "4"], winner=winner, outcome=outcome,
                    scores={"3": ["0.0" if outcome == "Forfeit" else "2.80"] * 7,
                            "4": ["0.0" if outcome == "Forfeit" else "3.100"] * 7})
                embed = score_embed(final, "QF2", snapshot, {"3": "Left", "4": "Right"})
                if outcome == "Forfeit":
                    self.assertNotIn(str(STAR_EMOJI), embed.description)
                    self.assertEqual(embed.fields, [])
                    self.assertEqual(embed.description, f"Left {LOSS_EMOJI} vs. Right {WIN_EMOJI} · Forfeit")
                else:
                    district_rows = embed.description.splitlines()[2:]
                    self.assertEqual(len(district_rows), 7)
                    self.assertTrue(all(district in row for district, row in zip(FINAL_DISTRICTS, district_rows, strict=True)))
                    self.assertEqual(embed.fields[0].value, f"14{STAR_EMOJI} 560% — 21{STAR_EMOJI} 700%")
                    self.assertIn(f"Left {LOSS_EMOJI}", embed.description)
                    self.assertIn(f"Right {WIN_EMOJI}", embed.description)
                    self.assertEqual(len(embed.fields), 1)

    async def test_market_pools_render_whole_percent_shares_and_omit_closed_controls(self):
        final = self.edition()
        final.active = True
        market = FinalBettingMarket.model_construct(id="market", node_id="QF2", contestants=["3", "4"],
            pools={"3": 4000, "4": 6000}, desired_winner="4")
        for state, label in (("OPEN", "Open"), ("CLOSED", "Closed"), ("SETTLING", "Paying out"),
                             ("CORRECTING", "Paying out"), ("PAID", "Paid"), ("REFUNDED", "Refunded")):
            with self.subTest(state=state):
                market.state = state
                pool = market_pool_lines(market, {"3": "Left", "4": "Right"})
                self.assertEqual(pool.splitlines(), [f"Left · 4,000 {TOKEN_EMOJI} (40%)",
                                                     f"Right · 6,000 {TOKEN_EMOJI} (60%)"])
                card, *controls = round_betting_components(
                    final, "Quarterfinals", [market], {"3": None, "4": None}, [],
                )
                self.assertIn(f"· {label} · 10,000", card[1].content)
                self.assertTrue(card[1].content.startswith("`QF2` "))
                self.assertEqual(str(WIN_EMOJI) in card[1].content, state == "PAID")
                # A paid market marks both players: the loser (3) down, the winner (4) up.
                self.assertEqual(f" {LOSS_EMOJI} vs. " in card[1].content, state == "PAID")
                self.assertEqual(f" {WIN_EMOJI} · Paid" in card[1].content, state == "PAID")
                self.assertFalse(any(isinstance(item, ipy.ActionRow) for item in card))
                self.assertEqual(card[-1].content, v2_footer_text())
                self.assertEqual(bool(controls), state == "OPEN")
        market.pools = {}
        self.assertEqual(market_pool_lines(market, {"3": "Left", "4": "Right"}).splitlines(),
                         [f"Left · 0 {TOKEN_EMOJI}", f"Right · 0 {TOKEN_EMOJI}"])

    def test_pool_shares_are_whole_percents_that_add_up_to_one_hundred(self):
        market = FinalBettingMarket.model_construct(contestants=["3", "4"], pools={})
        # Plain rounding would give 33% + 66% or 1% + 100%; the leftover point goes to the larger remainder.
        for pools, expected in (((1, 2), [33, 67]), ((2, 1), [67, 33]), ((1, 199), [1, 99]),
                                ((26_501, 20_000), [57, 43]), ((5, 0), [100, 0]), ((7, 7), [50, 50])):
            with self.subTest(pools=pools):
                market.pools = dict(zip(market.contestants, pools, strict=True))
                shares = pool_shares(market)
                self.assertEqual([shares[user] for user in market.contestants], expected)
                self.assertEqual(sum(shares.values()), 100)
        market.pools = {}
        self.assertEqual(pool_shares(market), {})
