import unittest

from elo_bot.config.game import RETRY_CLAN_SUFFIX
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.core.token_items import TokenItem
from elo_bot.db import BaseLink, Match, Participant
from elo_bot.db.token_models import TokenWallet
from elo_bot.features.hosting.practice_retry_ui import (
    PRACTICE_WINDOW_SECONDS,
    RetryEligibility,
    RetryPaymentPlan,
    check_match_retry_eligibility,
    plan_retry_payment,
    preferred_retry_clan,
)

DISTRICTS = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
HELPER_BASE = BaseLink(link="https://link.clashofclans.com/?action=OpenLayout&id=TH1", image="https://img/1",
                       base_quality="Great")
SUBMITTED_BASE = BaseLink(link="https://link.clashofclans.com/?action=OpenLayout&id=TH2", image="https://img/2")
PRESET_BASE = BaseLink(link="https://link.clashofclans.com/?action=OpenLayout&id=TH3", image="https://img/3",
                       expiration_date=9999999999.0)
PRIVATE_BASE = BaseLink(link="https://link.clashofclans.com/?action=OpenLayout&id=TH4", image="https://img/4",
                        base_quality="Private")


def _match(
        *,
        is_challenge: bool = False,
        is_autowin: bool = False,
        autowin_winner_id: str | None = None,
        p1_result: list[str | None] | None = None,
        p2_bases: list[BaseLink | None] | None = None,
) -> Match:
    return Match.model_construct(
        token="tok",
        format="ordinary_three",
        matched_time=1.0,
        thread="900",
        is_challenge=is_challenge,
        is_autowin=is_autowin,
        autowin_winner_id=autowin_winner_id,
        final_districts=list(DISTRICTS),
        participants=[
            Participant.model_construct(
                user_id="1", format="ordinary_three",
                districts=list(DISTRICTS), bases=[HELPER_BASE, HELPER_BASE, HELPER_BASE],
                result=p1_result if p1_result is not None else ["2.85", "3.100", "2.70"],
            ),
            Participant.model_construct(
                user_id="2", format="ordinary_three",
                districts=list(DISTRICTS),
                bases=p2_bases if p2_bases is not None else [HELPER_BASE, SUBMITTED_BASE, PRESET_BASE],
                result=[None, None, None],
            ),
        ],
    )


class TestPracticeRetryRules(unittest.TestCase):
    def test_match_retry_eligibility_rules(self):
        final_match = Match.model_construct(
            token="final-tok", format="elo_final_seven", final_id="f1", final_node_id="QF1",
            matched_time=1.0, thread="901", final_districts=list(FINAL_DISTRICTS),
            participants=[
                Participant.model_construct(user_id="1", format="elo_final_seven",
                                            districts=list(FINAL_DISTRICTS), bases=[HELPER_BASE] * 7,
                                            result=["3.100"] * 7),
                Participant.model_construct(user_id="2", format="elo_final_seven",
                                            districts=list(FINAL_DISTRICTS), bases=[HELPER_BASE] * 7,
                                            result=["3.100"] * 7),
            ],
        )
        cases = [
            ("normal match helper base unlocks once caller result recorded",
             _match(), "1", "Barbarian Camp", True),
            ("challenge match helper base allowed",
             _match(is_challenge=True), "1", "Barbarian Camp", True),
            ("finals refused",
             final_match, "1", FINAL_DISTRICTS[0], False),
            ("outside thread refused",
             None, "1", "Barbarian Camp", False),
            ("non-participant refused",
             _match(), "999", "Barbarian Camp", False),
            ("autowin refused",
             _match(is_autowin=True), "1", "Barbarian Camp", False),
            ("pending autowin winner refused",
             _match(autowin_winner_id="1"), "1", "Barbarian Camp", False),
            ("incomplete caller result refused",
             _match(p1_result=["2.85", None, "2.70"]), "1", "Barbarian Camp", False),
            ("opponent without recorded result refused",
             _match(), "2", "Barbarian Camp", False),
            ("district not in match refused",
             _match(), "1", "Goblin Mines", False),
            ("user submitted base refused",
             _match(), "1", "Balloon Lagoon", False),
            ("preset base refused",
             _match(), "1", "Dragon Cliffs", False),
            ("private base refused",
             _match(p2_bases=[PRIVATE_BASE, HELPER_BASE, HELPER_BASE]), "1", "Barbarian Camp", False),
            ("missing base refused",
             _match(p2_bases=[None, HELPER_BASE, HELPER_BASE]), "1", "Barbarian Camp", False),
        ]
        for label, match, user_id, district, allowed in cases:
            with self.subTest(label=label):
                outcome = check_match_retry_eligibility(match, user_id, district)
                if allowed:
                    self.assertIsInstance(outcome, RetryEligibility)
                    self.assertEqual((outcome.caller_index, outcome.opponent_index, outcome.district_index), (0, 1, 0))
                else:
                    self.assertIsInstance(outcome, str)

    def test_payment_plan_prefers_owned_card_and_falls_back_to_debt_free_tokens(self):
        cases = [
            ("owned card used even with zero balance", {TokenItem.RETRY: 1}, 0, "card"),
            ("owned card used even with debt", {TokenItem.RETRY: 2}, -500, "card"),
            ("auto-buy with exact tokens", {}, 1000, "tokens"),
            ("insufficient tokens refused", {}, 999, None),
            ("debt refused for auto-buy", {}, -200, None),
        ]
        for label, inventory, balance, expected_kind in cases:
            with self.subTest(label=label):
                wallet = TokenWallet.model_construct(id="1", user_id="1", balance=balance, inventory=inventory)
                plan = plan_retry_payment(wallet)
                if expected_kind is None:
                    self.assertIsInstance(plan, str)
                else:
                    self.assertIsInstance(plan, RetryPaymentPlan)
                    self.assertEqual(plan.kind, expected_kind)
                    self.assertEqual(plan.price, 1000)

    def test_retry_clan_suffix_and_preferred_clan_selection(self):
        self.assertEqual(RETRY_CLAN_SUFFIX, " · Retry")
        self.assertEqual(PRACTICE_WINDOW_SECONDS, 600)
        war = Match.model_construct(is_war=True, host_clans=["#CLAN1", "#CLAN2"])
        self.assertEqual(preferred_retry_clan(war, 0), "#CLAN1")
        self.assertEqual(preferred_retry_clan(war, 1), "#CLAN2")
        live = Match.model_construct(is_war=False, host_clans=["#LIVE", None])
        self.assertEqual(preferred_retry_clan(live, 1), "#LIVE")
