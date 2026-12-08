import unittest

from beanie import PydanticObjectId
import interactions as ipy

from elo_bot.config.emojis import TOKEN_EMOJI
from elo_bot.core.finals import ROUND_NODES, FinalError
from elo_bot.db import EloFinal
from elo_bot.db.season_models import FinalBettingPost
from elo_bot.db.token_models import FinalBettingMarket
from elo_bot.discord.embeds import add_line_fields
from elo_bot.discord.mentions import mention_user
from elo_bot.features.finals.bracket import advance_nodes, automatic_pairs, build_bracket
from elo_bot.features.finals.bracket_editor import editor_view, swapped_pairs
from elo_bot.features.finals.dashboard import (
    DashboardState, available_actions, dashboard_controls, dashboard_embed, start_work,
)
from elo_bot.features.tokens.round_betting import _signature


class TestFinalDashboard(unittest.TestCase):
    def edition(self, count=8):
        return EloFinal.model_construct(id=PydanticObjectId(), season_number=7, active=True,
            entrant_ids=[str(user) for user in range(count)], seed_elo={str(user): 2000 - user for user in range(count)},
            player_nicknames={str(user): f"Player {user}" for user in range(count)})

    def test_setup_seed_order_and_nicknames_do_not_expose_manager_fields_to_players(self):
        final = self.edition()
        final.seed_elo["7"] = 2200
        names = {str(user): f"**[Player {user}](<https://discordapp.com/users/{user}>)**" for user in range(8)}
        names["6"] = "**[Discord Six](<https://discordapp.com/users/6>)**"
        state = DashboardState(final, submitted=42)
        manager = dashboard_embed(state, names, manager=True)
        entrants = manager.fields[0].value
        self.assertTrue(entrants.startswith("1. **[Player 7]"))
        self.assertNotIn("(Player 6)", entrants)
        self.assertNotIn("(Player 7)", entrants)
        player = dashboard_embed(state, names, manager=False)
        self.assertEqual([field.name for field in player.fields], ["**Predictions**"])
        self.assertEqual(player.fields[0].value, "Not opened · 42 submitted")
        self.assertEqual(available_actions(state), [("bracket", "Create Bracket")])

    def test_matches_are_grouped_by_round_and_real_quarterfinals_fit_one_field(self):
        final = self.edition()
        final.state = "RUNNING"
        final.nodes = build_bracket(final, automatic_pairs(final))
        for index, node in enumerate(final.nodes.values()):
            node.thread_id = str(10 ** 18 + index)
        short = {str(user): f"**[Player {user}](<https://discordapp.com/users/{user}>)**" for user in range(8)}
        manager = dashboard_embed(DashboardState(final, submitted=0), short, manager=True)
        self.assertEqual([field.name for field in manager.fields][:3],
                         ["**Quarterfinals**", "**Semifinals**", "**Final**"])
        self.assertEqual(manager.fields[0].value.count("\n"), 3)
        # Real names from a live Final whose single Matches field overflowed: four decided quarterfinals with
        # thread links, where each name is a profile link and each result marker is a custom emoji.
        real = ["SenFGr", "sterdam", "Tobisko", "deathstar", "Spyke", "Sushi", "Mattia", "Al Pal"]
        names = {str(user): mention_user(None, str(1349362996769591300 + user), display_name=real[user])
                 for user in range(8)}
        for index, key in enumerate(ROUND_NODES["Quarterfinals"]):
            final.nodes[key].winner = final.nodes[key].contestants[0]
            final.nodes[key].thread_id = str(1349362996769591378 + index)
        manager = dashboard_embed(DashboardState(final, submitted=0), names, manager=True)
        field_names = [field.name for field in manager.fields]
        self.assertEqual(field_names[:3], ["**Quarterfinals**", "**Semifinals**", "**Final**"])
        self.assertEqual(manager.fields[0].value.count("\n"), 3)
        self.assertTrue(all(len(field.value) <= 1024 for field in manager.fields))

    def test_a_line_list_longer_than_one_field_continues_under_a_blank_name(self):
        embed = ipy.Embed()
        lines = [f"{index} " + "x" * 298 for index in range(7)]  # 300 characters each: three fit in 1,024
        add_line_fields(embed, "**Quarterfinals**", lines)
        self.assertEqual([field.name for field in embed.fields], ["**Quarterfinals**", "\u200b", "\u200b"])
        self.assertEqual([field.value.split("\n") for field in embed.fields], [lines[:3], lines[3:6], lines[6:]])

    def test_start_offers_each_pairing_once_its_players_are_known_and_offers_recovery_first(self):
        final = self.edition()
        final.nodes = build_bracket(final, automatic_pairs(final))
        final.state = "BRACKET_READY"
        work = start_work(DashboardState(final))
        self.assertEqual((work.pairings, work.label(final)), (("QF1", "QF2", "QF3", "QF4"), "Quarterfinals"))
        self.assertEqual(available_actions(DashboardState(final)),
                         [("open", "Open Predictions"), ("round", "Start Quarterfinals")])
        final.prediction_state = "OPEN"
        self.assertEqual(available_actions(DashboardState(final))[0], ("close", "Close Predictions"))
        for key in ("QF1", "QF2", "QF3", "QF4"):
            final.nodes[key].thread_id = str(100 + int(key[-1]))
        # Threads exist but betting has not opened yet, so the quarterfinals can still be resumed.
        self.assertEqual(start_work(DashboardState(final)).pairings, ("QF1", "QF2", "QF3", "QF4"))

        def market(key):
            return FinalBettingMarket.model_construct(
                id=f"market-{key}", node_id=key, contestant_revision=final.nodes[key].contestant_revision,
                announcement_signature="round:123", contestants=list(final.nodes[key].contestants))

        markets = [market(key) for key in ("QF1", "QF2", "QF3", "QF4")]
        final.betting_posts["Quarterfinals"] = FinalBettingPost(message_id="123",
            signature=_signature(final, "Quarterfinals", markets))
        state = DashboardState(final, markets)
        self.assertFalse(start_work(state))

        # Two quarterfinals are decided: their semifinal can start while the others are still played.
        for key in ("QF1", "QF2"):
            final.nodes[key].winner = final.nodes[key].contestants[0]
        advance_nodes(final.nodes)
        self.assertEqual((start_work(state).pairings, start_work(state).label(final)), (("SF1",), "SF1"))
        self.assertIn(("round", "Start SF1"), available_actions(state))
        for key in ("QF3", "QF4"):
            final.nodes[key].winner = final.nodes[key].contestants[0]
        advance_nodes(final.nodes)
        self.assertEqual(start_work(state).label(final), "Semifinals")
        final.nodes["SF1"].thread_id = "201"
        markets.append(market("SF1"))
        self.assertEqual(start_work(DashboardState(final, markets)).pairings, ("SF2",))

        final.repair_pending = True
        self.assertFalse(start_work(state))
        self.assertEqual(available_actions(DashboardState(final))[0], ("recover", "Retry Now"))

    def test_manager_dashboard_links_threads_without_leaking_them(self):
        final = self.edition()
        final.state = "RUNNING"
        final.nodes = build_bracket(final, automatic_pairs(final))
        final.nodes["QF2"].thread_id = "777"
        final.guild_id, final.channel_id = 123, 456
        final.lineup_message_id, final.bracket_message_id = "10", "11"
        final.betting_posts = {"Quarterfinals": FinalBettingPost(message_id="12", channel_id=457),
                               "Semifinals": FinalBettingPost(attempted=True)}
        market = FinalBettingMarket.model_construct(id="market", node_id="QF2", state="OPEN", pools={"3": 1000},
                                                    contestant_revision=0)
        paid = FinalBettingMarket.model_construct(id="paid", node_id="QF1", state="PAID", desired_winner="0",
                                                  contestant_revision=0)
        state = DashboardState(final, [market, paid], 42)
        manager = dashboard_embed(state, {}, manager=True)
        player = dashboard_embed(state, {}, manager=False)
        text = "\n".join(field.value for field in manager.fields)
        self.assertIn("<#777>", text)
        fields = {field.name: field.value for field in manager.fields}
        self.assertEqual(fields["**Announcements**"], "[Lineup](https://discord.com/channels/123/456/10)\n"
                         "[Bracket](https://discord.com/channels/123/456/11)\n"
                         "[QF Betting](https://discord.com/channels/123/457/12)")
        self.assertEqual(fields["**Betting**"], f"QF2 · Open · 1,000 {TOKEN_EMOJI}\nQF1 · Paid · 0 {TOKEN_EMOJI}")
        self.assertNotIn("<#", "\n".join(field.value for field in player.fields))
        self.assertEqual([field.name for field in player.fields],
                         ["**Quarterfinals**", "**Semifinals**", "**Final**", "**Predictions**", "**Betting**"])
        self.assertTrue(all(len(field.value) <= 1024 for field in manager.fields + player.fields))
        final.champion = "1"
        final.predictions_ever_opened = True
        final.prediction_state = "CLOSED"
        market.state = "REFUNDED"
        self.assertEqual(available_actions(state)[-1], ("end", "End Final"))
        self.assertTrue(all(len(button.custom_id) <= 100 for row in dashboard_controls(state, "9") for button in row.components))
        final.active = False
        self.assertEqual(dashboard_controls(state, "9"), [])

    def test_slot_swaps_preserve_roster_and_reject_double_byes(self):
        final = self.edition(5)
        final.manual_draft = automatic_pairs(final)
        final.draft_owner = "9"
        original = {key: list(pair) for key, pair in final.manual_draft.items()}
        self.assertEqual(original, {"QF1": ["0", None], "QF2": ["3", "4"], "QF3": ["1", None], "QF4": ["2", None]})
        pairs = swapped_pairs(final, ["QF1:0", "QF2:0"])
        self.assertEqual(pairs["QF1"], ["3", None])
        self.assertEqual(pairs["QF2"], ["0", "4"])
        with self.assertRaises(FinalError):
            swapped_pairs(final, ["QF1:0", "QF3:1"])
        self.assertEqual(final.manual_draft, original)
        embed, controls = editor_view(final, {})
        menu = controls[0].components[0]
        self.assertEqual(menu.min_values, 2)
        self.assertEqual(menu.max_values, 2)
        self.assertEqual(len(menu.options), 8)
        self.assertEqual(menu.options[0].description, "Seed 1 · 2000 Elo")
        self.assertEqual(menu.options[1].description, "Bye")
        self.assertTrue(all(len(option.label) <= 100 for option in menu.options))
        self.assertEqual(embed.description.count("`QF"), 4)
