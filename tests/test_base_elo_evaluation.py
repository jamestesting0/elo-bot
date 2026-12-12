import json
import unittest

from elo_bot.core.base_elo import base_elo, display_base_elo
from elo_bot.core.base_review import Defense, unseeded_base_elo
from scripts.evaluate_base_elo import evaluate, freeze


class TestBaseEloEvaluation(unittest.TestCase):
    def test_scale_is_continuous_across_tiers_and_extends_beyond_them(self):
        scores = [765, 866, 967, 989, 1011, 1054, 1097]
        self.assertEqual(list(map(display_base_elo, scores)), [850, 950, 1050, 1100, 1150, 1250, 1350])
        ratings = [display_base_elo(n / 10) for n in range(5000, 15001)]
        self.assertEqual(ratings, sorted(ratings))

    def test_stored_start_is_used_once_then_fades_without_clipping(self):
        self.assertIsNone(base_elo(None, 0, None))
        self.assertEqual(base_elo(None, 0, 967), 1050)
        self.assertEqual(base_elo(1027.5, 5, 967), 1150)
        self.assertEqual(base_elo(1027.5, 5000, 967), 1188)
        self.assertEqual(base_elo(1027.5, 5000, None), 1188)

    def test_returning_attackers_carry_skill_but_current_form_still_matters(self):
        strong = tuple(Defense(f"strong{i}", 2, 2) for i in range(6))
        weak = tuple(Defense(f"weak{i}", 2, 2) for i in range(6))

        def compare(season):
            common = tuple(Defense(d.attacker, season, 3 if d in strong else 1) for d in strong + weak)
            a, b, _ = unseeded_base_elo(["Dragon Cliffs"] * 3, [strong, weak, common])
            return a - b

        self.assertGreater(compare(1), 0)
        self.assertGreater(compare(2), compare(1))

    def test_attacker_effects_converge_even_with_a_neutral_layout(self):
        rows = [(1, user, 1, "Dragon Cliffs", "a", "Good", stars, None, None)
                for user, stars in (("x", 3), ("y", 1))]
        model = freeze(rows, "elo_beta", 2)["models"]["calibrated_history"]
        self.assertAlmostEqual(model["career"]["x"], 0.70607 / 5)
        self.assertAlmostEqual(model["seasonal"]["x:1"], 0.70607 / 5)
        self.assertAlmostEqual(model["layouts"]["a"], 0)

    def test_uneven_exposure_does_not_shift_the_districts_neutral_rating(self):
        few = tuple(Defense(str(i), 1, 1) for i in range(6))
        many = tuple(Defense(str(i), 1, 3) for i in range(150))
        scores = unseeded_base_elo(["Dragon Cliffs"] * 10, [few, many] * 5)
        self.assertAlmostEqual(sum(scores) / len(scores), 1000, places=3)

    def test_scoring_frozen_ratings_excludes_repeats_and_missing_snapshots(self):
        rows = [(10, str(i), 3, "Dragon Cliffs", layout, "Great", stars, 1050, 1150)
                for i in range(6) for layout, stars in (("tough", 1), ("easy", 3))]
        saved = json.dumps(freeze(rows, "elo_beta", 100), sort_keys=True)
        frozen = json.loads(saved)
        attacks = [(200, user, 4, "Dragon Cliffs", layout, "Great", stars, elo, 1100)
                   for user, elo in (("0", 1050), ("6", 1050), ("7", None))
                   for layout, stars in (("tough", 1), ("easy", 3))]
        result = evaluate(frozen, attacks)
        self.assertEqual(len(result), 8)
        expected = {"carry_history_5": 5 / 11,
                    "calibrated_history": ((1 - 0.90072 * 6 / 11)**2 + (0.08153 + 0.95678 * 2 - 2)**2)**0.5}
        for name, metrics in result.items():
            self.assertEqual((metrics["attacks"], metrics["pairs"], metrics["accuracy"]), (2, 1, 1))
            self.assertAlmostEqual(metrics["rmse"], expected.get(name, 1 / 3))
        self.assertEqual(json.dumps(frozen, sort_keys=True), saved)
        self.assertIsNone(evaluate(frozen, [])["history"]["accuracy"])

    def test_elo_terms_can_stay_zero_when_player_ratings_are_uninformative(self):
        rows = [(10, str(i), 3, "District", "a", "Great", 3 if i < 6 else 1, 900 + 30 * i, 1300)
                for i in range(12)]
        models = freeze(rows, "elo_beta", 100)["models"]
        self.assertEqual(models["matched"]["slope"], 0)
        self.assertEqual(models["peak"]["slope"], 0)
        self.assertEqual(models["matched"]["layouts"], models["history"]["layouts"])
