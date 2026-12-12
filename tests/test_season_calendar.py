import unittest
from datetime import UTC, datetime, timedelta

from elo_bot.core.season_calendar import season_calendar

OCTOBER_RESET = datetime(2026, 10, 4, 10, 34, tzinfo=UTC)
DECEMBER = datetime(2026, 12, 7, 7, tzinfo=UTC)
JANUARY = datetime(2027, 1, 4, 7, tzinfo=UTC)
FEBRUARY = datetime(2027, 2, 1, 7, tzinfo=UTC)


class TestSeasonCalendar(unittest.TestCase):
    def test_dates_follow_the_first_monday_after_the_last_reset(self):
        calendar = season_calendar(datetime(2026, 11, 19, tzinfo=UTC), OCTOBER_RESET, None)
        self.assertEqual(calendar.season_ends, DECEMBER)
        self.assertEqual(calendar.season_ends.weekday(), 0)
        self.assertEqual(calendar.final_selection.weekday(), 0)
        self.assertEqual((DECEMBER - calendar.final_selection).days, 14)

    def test_a_reset_a_day_early_or_late_opens_the_same_season(self):
        for reset in (datetime(2026, 10, 4, 10, tzinfo=UTC), datetime(2026, 10, 6, 10, tzinfo=UTC)):
            with self.subTest(reset=reset):
                self.assertEqual(season_calendar(datetime(2026, 11, 1, tzinfo=UTC), reset, None).season_ends, DECEMBER)

    def test_without_an_archive_the_old_end_does_not_skip_the_extension_month(self):
        for now in (datetime(2026, 11, 30, 7, tzinfo=UTC), DECEMBER, datetime(2026, 12, 12, tzinfo=UTC)):
            with self.subTest(now=now):
                self.assertEqual(season_calendar(now, None, None).season_ends, JANUARY)

    def test_season_runs_on_until_its_final_starts(self):
        deadline = datetime(2026, 11, 30, 7, tzinfo=UTC)
        for now, final_started, ends in (
            (deadline - timedelta(seconds=1), None, DECEMBER),
            (deadline, None, JANUARY),
            (datetime(2026, 12, 12, tzinfo=UTC), None, JANUARY),
            (datetime(2026, 12, 28, 7, tzinfo=UTC), None, FEBRUARY),
            (FEBRUARY, datetime(2026, 11, 29, tzinfo=UTC), DECEMBER),
            (FEBRUARY, datetime(2026, 12, 4, 8, tzinfo=UTC), JANUARY),
            (FEBRUARY, datetime(2026, 12, 29, tzinfo=UTC), FEBRUARY),
            (FEBRUARY, None, datetime(2027, 3, 1, 7, tzinfo=UTC)),
        ):
            with self.subTest(now=now, final_started=final_started):
                calendar = season_calendar(now, OCTOBER_RESET, final_started)
                self.assertEqual(calendar.season_ends, ends)
                self.assertEqual(calendar.final_selection, ends - timedelta(days=14))
