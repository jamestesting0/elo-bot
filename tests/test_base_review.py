import unittest

from elo_bot.core.base_review import Defense, ReviewLayout, review_tiers
from elo_bot.features.bases.layouts.review import CatalogRow, _defenses
from elo_bot.features.seasons.selection import SeasonWindowRow


def layout(number, quality, stars, *, excluded=()):
    rows = tuple(Defense(str(player), 2, score) for player, score in enumerate(stars))
    return ReviewLayout(str(number), "Dragon Cliffs", quality, rows, frozenset(excluded))


def catalog():
    return [
        layout(0, "Good", [1] * 8),
        *(layout(i, "Good", [3] * 8) for i in range(1, 6)),
        *(layout(i, "Great", [2] * 8) for i in range(6, 12)),
    ]


DEMAND = {("Dragon Cliffs", "Good"): {"new"}, ("Dragon Cliffs", "Great"): {"new"}}


class TestTierReview(unittest.TestCase):
    def test_recent_defenses_span_resets_then_age_into_manual_review(self):
        bases = []
        day = 86400
        for base in catalog():
            rows = tuple(Defense(r.attacker, 1 if i < 4 else 2, r.stars, (i + 1) * day)
                         for i, r in enumerate(base.defenses))
            bases.append(ReviewLayout(base.id, base.district, base.quality, rows, base.excluded))
        fresh, = review_tiers(bases, 8 * day, DEMAND).proposals
        self.assertEqual(fresh.category, "Recommended")
        older, = review_tiers(bases, 10 * day, DEMAND).proposals
        self.assertEqual((older.category, older.recent_attackers, older.attackers), ("Worth Reviewing", 6, 8))

    def test_inactive_season_can_surface_old_outliers_without_recommending_them(self):
        report = review_tiers(catalog(), 90 * 86400, {})
        self.assertEqual(report.eligible, 0)
        row, = report.proposals
        self.assertEqual((row.layout.id, row.target, row.category), ("0", "Great", "Worth Reviewing"))
        self.assertEqual((row.attackers, row.recent_attackers), (8, 0))
        self.assertTrue(row.historical)
        self.assertFalse(row.demand_known)

    def test_same_players_across_seasons_do_not_inflate_history_depth(self):
        bases = catalog()
        old = tuple(Defense(str(i), season, 1) for season in (1, 2) for i in range(4))
        bases[0] = ReviewLayout("0", "Dragon Cliffs", "Good", old, frozenset())
        self.assertFalse(review_tiers(bases, 3, DEMAND).proposals)

    def test_equal_raw_scores_are_harder_against_stronger_attackers_in_the_selected_season(self):
        bases = []
        for i in range(12):
            if i < 2:
                results = [Defense(str(user), 2, 2) for user in range(8 * i, 8 * i + 8)]
            else:
                results = [Defense(str(user), season, 3 if (user < 8) == (season == 2) else 1)
                           for user in range(16) for season in (1, 2)]
            bases.append(ReviewLayout(str(i), "Dragon Cliffs", "Good" if i < 6 else "Great",
                                      tuple(results), frozenset()))

        row, = review_tiers(bases, 2, DEMAND).proposals
        self.assertEqual((row.layout.id, row.raw, row.target), ("0", 2, "Great"))
        self.assertLess(row.adjusted, 2)

    def test_strong_defense_stays_recommended_after_each_attacker_is_removed(self):
        report = review_tiers(catalog(), 2, DEMAND, quality="Good", direction="Promotions")
        self.assertEqual((report.evaluated, report.eligible), (6, 6))
        row, = report.proposals
        self.assertEqual((row.layout.id, row.target, row.category, row.consistent), ("0", "Great", "Recommended", 8))
        self.assertLess(row.adjusted, row.boundary)
        self.assertFalse(review_tiers(catalog(), 2, DEMAND, direction="Demotions").proposals)

    def test_current_attacker_count_and_stability_are_distinct(self):
        bases = catalog()
        bases[0] = layout(0, "Good", [1] * 7)
        self.assertFalse(review_tiers(bases, 2, DEMAND).proposals)
        bases[0] = layout(0, "Good", [0, 1, 1, 2, 2, 2, 2, 2])
        row, = review_tiers(bases, 2, DEMAND).proposals
        self.assertEqual(row.category, "Worth Reviewing")
        self.assertEqual(row.consistent, 7)

    def test_small_pools_missing_demand_and_last_unseen_choices_block_a_move(self):
        cases = [
            (catalog()[:3] + catalog()[6:], DEMAND, "at least 3"),
            (catalog(), {}, "No recorded demand"),
            (catalog()[:2] + [layout(i, "Good", [3] * 8, excluded=("new",)) for i in range(2, 6)]
             + catalog()[6:], DEMAND, "unseen"),
        ]
        for bases, demand, reason in cases:
            with self.subTest(reason=reason):
                row, = review_tiers(bases, 2, demand, quality="Good").proposals
                self.assertEqual(row.category, "Blocked")
                self.assertIn(reason, row.blocked)

    def test_one_attacker_cannot_count_twice_and_conflicting_first_results_are_omitted(self):
        base = CatalogRow(_id="000000000000000000000001", district="Dragon Cliffs", quality="Good", link="link",
                          records=[["1", 3, 100, 19], ["1", 2, 80, 10], ["1", 1, 60, 9], ["1", 2, 80, 20],
                                   ["2", 3, 100, 12], ["2", 1, 50, 12], ["3", 3, 100], ["4", 2, 70, 13],
                                   ["5", 3, 100, 18], ["6", 3, 100, 15]])
        windows = [SeasonWindowRow(season_number=1, start=1, end=10), SeasonWindowRow(season_number=2, start=10, end=20)]
        hits = {(str(u), base.district, s, x): [t] for u, s, x, t in (r for r in base.records if len(r) == 4)}
        hits["1", base.district, 2, 80] = [10]
        hits["4", base.district, 2, 70] = [13, 14]
        hits["5", base.district, 3, 100] = []
        hits["6", base.district, 3, 100] = [20]
        rows = _defenses(base, windows, hits)
        self.assertCountEqual([row for row in rows if row.verified],
                              [Defense("1", 1, 1, 9, average=1), Defense("1", 2, 2, 19, average=2.5)])
        self.assertEqual({row.attacker for row in rows if not row.verified}, {"3", "4", "5", "6"})
