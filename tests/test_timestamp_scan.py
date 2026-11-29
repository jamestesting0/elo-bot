import unittest
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from elo_bot.core.timestamp_scan import find_time_phrases, resolve_time_phrase
from elo_bot.features.timestamps.zones import place_zones


BERLIN = ZoneInfo("Europe/Berlin")
# Sunday 29 November 2026, 13:00 in Berlin and 07:00 in New York.
SENT = datetime(2026, 11, 29, 12, tzinfo=UTC)


def utc(day: int, hour: int, minute: int = 0, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, minute, tzinfo=UTC)


def converted(text: str, *, sent: datetime = SENT, zone: ZoneInfo | None = BERLIN):
    """Each found phrase with its (start, end) spans and whether the date is shown."""
    results = []
    for phrase in find_time_phrases(text, place_zones):
        resolution = resolve_time_phrase(phrase, sent, zone)
        spans = None if resolution is None else [(span.start, span.end) for span in resolution.spans]
        results.append((phrase.text, spans, resolution.dated if resolution else None))
    return results


class TestTimestampScan(unittest.TestCase):
    def test_scheduling_messages_convert_each_written_time_in_order(self):
        self.assertEqual(converted("<@583976753542725632> monday at 21 utc?"),
                         [("monday at 21 utc", [(utc(30, 21), None)], True)])
        self.assertEqual(converted("On weekdays, i pretty much have 7:00pm est-9:00pm est as my only open window and "
                                   "\nit’s 22:00-0:00 UTC?"), [
            ("7:00pm est-9:00pm est", [(utc(30, 0), utc(30, 2))], False),
            ("22:00-0:00 UTC", [(utc(29, 22), utc(30, 0))], False),
        ])
        self.assertEqual(converted("How about Friday 22:00 UTC?"),
                         [("Friday 22:00 UTC", [(utc(4, 22, month=12), None)], True)])

    def test_numbers_that_are_not_times_are_ignored(self):
        for text in ("at 9 stars", "I got 3 stars on 2 bases", "2.10⭐ 81.50%", "TH16 hit 16:9", "score 2-1",
                     "at 9-10 stars", "lvl 9 at 50%", "upgraded from 7 to 9", "we need 25 attacks at 3 stars each",
                     "<@583976753542725632> 19", "<t:1764536400:F> works", "see you Friday", "noon",
                     "https://link.clashofclans.com/en?action=OpenLayout&id=TH16%3AHV%3A21:00", "c'mon at 9 stars",
                     "we're at 4-3", "currently at 2-1", "got 2 at 3⭐", "at 3 <:star3:123456789012345678>",
                     "option 1a or 1b", "district 2p", "9 ist gut", "we're at 2*", "rated it 9/10", "||9pm|| EST",
                     "is 9pm in your time zone ok?", "9pm your tz", "at 9pm, your time", "9pm or 10pm in your time zone",
                     "can you do 9pm? whats that in ur time"):
            with self.subTest(text=text):
                self.assertEqual(find_time_phrases(text, place_zones), ())

    def test_hour_without_am_or_pm_uses_context_then_the_next_occurrence(self):
        morning = datetime(2026, 11, 29, 7, tzinfo=UTC)
        for text, sent, expected in (
            ("at 9", SENT, ("at 9", [(utc(29, 20), None)], False)),
            ("at 9", morning, ("at 9", [(utc(29, 8), None)], False)),
            ("at 10", SENT, ("at 10", [(utc(29, 21), None)], False)),
            ("at 07:30", SENT, ("at 07:30", [(utc(30, 6, 30), None)], False)),
            ("tomorrow at 9", SENT, ("tomorrow at 9", [(utc(30, 8), None), (utc(30, 20), None)], True)),
            ("today at 9", SENT, ("today at 9", [(utc(29, 20), None)], True)),
            ("tonight 9", morning, ("tonight 9", [(utc(29, 20), None)], True)),
            ("9 in the morning", SENT, ("9 in the morning", [(utc(30, 8), None)], False)),
            ("war starts at midnight tonight", SENT, ("at midnight tonight", [(utc(29, 23), None)], True)),
            ("tonight at 1", SENT, ("tonight at 1", [(utc(30, 0), None)], True)),
            ("tonight at 2pm", morning, ("tonight at 2pm", [(utc(29, 13), None)], True)),
            ("tomorrow night at 1", SENT, ("tomorrow night at 1", [(utc(1, 0, month=12), None)], True)),
            ("this friday 9pm", SENT, ("this friday 9pm", [(utc(4, 20, month=12), None)], True)),
            ("today at midnight", SENT, ("today at midnight", [(utc(29, 23), None)], True)),
            ("tonight 11-1", SENT, ("tonight 11-1", [(utc(29, 22), utc(30, 0))], True)),
        ):
            with self.subTest(text=text, sent=sent):
                self.assertEqual(converted(text, sent=sent), [expected])

    def test_ranges_share_am_pm_and_cross_midnight(self):
        for text, expected in (
            ("lets do 7-9pm", ("7-9pm", [(utc(29, 18), utc(29, 20))], False)),
            ("11-1pm tomorrow", ("11-1pm tomorrow", [(utc(30, 10), utc(30, 12))], True)),
            ("between 7 and 9pm", ("between 7 and 9pm", [(utc(29, 18), utc(29, 20))], False)),
            ("is 9:30-midnight ok?", ("9:30-midnight", [(utc(29, 20, 30), utc(29, 23))], False)),
        ):
            with self.subTest(text=text):
                self.assertEqual(converted(text), [expected])

    def test_written_zones_override_the_writers_zone(self):
        july = datetime(2026, 7, 15, 12, tzinfo=UTC)
        self.assertEqual(converted("9pm EST", sent=july),
                         [("9pm EST", [(datetime(2026, 7, 16, 1, tzinfo=UTC), None)], False)])
        for text, expected in (
            ("9pm UTC+5:30", [("9pm UTC+5:30", [(utc(29, 15, 30), None)], False)]),
            ("22:00 UTC-23:00 UTC", [("22:00 UTC-23:00 UTC", [(utc(29, 22), utc(29, 23))], False)]),
            ("9pm London time", [("9pm London time", [(utc(29, 21), None)], False)]),
            ("9pm ET", [("9pm ET", [(utc(30, 2), None)], False)]),
            ("9pm et al", [("9pm", [(utc(29, 20), None)], False)]),
            ("9pm my time", [("9pm my time", [(utc(29, 20), None)], False)]),
            ("9pm your time", []),
            ("7pm EST - 9pm PST", [("7pm EST", [(utc(30, 0), None)], False), ("9pm PST", [(utc(30, 5), None)], False)]),
            ("9pm or 10pm EST", [("9pm", [(utc(30, 2), None)], False), ("10pm EST", [(utc(30, 3), None)], False)]),
            ("21:00 my time / 15:00 EST", [("21:00 my time", [(utc(29, 20), None)], False),
                                           ("15:00 EST", [(utc(29, 20), None)], False)]),
            ("Final at 21:00 Central European Time",
             [("at 21:00 Central European Time", [(utc(29, 20), None)], False)]),
            ("raid at 9pm germany time", [("at 9pm germany time", [(utc(29, 20), None)], False)]),
            ("9pm German time", [("9pm German time", [(utc(29, 20), None)], False)]),
            ("**9pm** EST", [("9pm EST", [(utc(30, 2), None)], False)]),
            ("21:00 UTC (22:00 CET)", [("21:00 UTC", [(utc(29, 21), None)], False),
                                       ("22:00 CET", [(utc(29, 21), None)], False)]),
            ("I can do 7pm-9pm your time", []),
            ("9pm EST, what is that in your time?", [("9pm EST", [(utc(30, 2), None)], False)]),
            ("9pm [EST]", [("9pm [EST]", [(utc(30, 2), None)], False)]),
            ("9pm, EST", [("9pm, EST", [(utc(30, 2), None)], False)]),
            ("9pm/10pm EST", [("9pm", [(utc(30, 2), None)], False), ("10pm EST", [(utc(30, 3), None)], False)]),
            ("got 2 at 3*, next war at 9pm EST", [("at 9pm EST", [(utc(30, 2), None)], False)]),
            ("9pm NZ time", [("9pm NZ time", [(utc(30, 8), None)], False)]),
            ("9pm Texas time", [("9pm Texas time", [(utc(30, 3), None)], False)]),
            ("9pm delhi time", [("9pm delhi time", [(utc(29, 15, 30), None)], False)]),
            ("um 21:00 ist gut", [("21:00", [(utc(29, 20), None)], False)]),
            ("9pm or 10pm your time", []),
        ):
            with self.subTest(text=text):
                self.assertEqual(converted(text), expected)

    def test_zone_names_that_span_several_clocks_are_unclear_instead_of_the_writers_zone(self):
        for text in ("9pm USA time", "9pm EU time", "21:00 Australia time", "9pm central asia time", "9pm AST",
                     "9pm EU", "9pm OCE", "9pm Georgia time", "9pm Narnia time"):
            with self.subTest(text=text):
                phrase, = find_time_phrases(text, place_zones)
                self.assertEqual((phrase.text, phrase.zone_unclear, phrase.needs_zone), (text, True, False))
                self.assertIsNone(resolve_time_phrase(phrase, SENT, BERLIN))

    def test_times_without_a_zone_wait_for_one_unless_written_or_relative(self):
        self.assertEqual(converted("monday at 21 utc? if not, 9pm or in 2 hours", zone=None), [
            ("monday at 21 utc", [(utc(30, 21), None)], True),
            ("9pm", None, None),
            ("in 2 hours", [(SENT + timedelta(hours=2), None)], True),
        ])

    def test_relative_words_count_from_when_the_message_was_sent(self):
        sent = datetime(2026, 11, 1, 10, tzinfo=UTC)
        self.assertEqual(converted("tomorrow at 9pm", sent=sent), [("tomorrow at 9pm", [(utc(2, 20), None)], True)])
        self.assertEqual(converted("the war ends in 3 hours and 20 minutes", sent=sent),
                         [("in 3 hours and 20 minutes", [(utc(1, 13, 20), None)], True)])
        self.assertEqual(converted("took them in 2 hours", sent=sent), [])

    def test_unclear_dates_keep_only_the_clock_time(self):
        self.assertEqual(converted("3/4 at 19:00"), [("3/4 at 19:00", [(utc(29, 18), None)], False)])
        self.assertEqual(converted("next week at 19"), [("at 19", [(utc(29, 18), None)], False)])
        self.assertEqual(converted("Friday 9pm or 10pm"), [
            ("Friday 9pm", [(utc(4, 20, month=12), None)], True),
            ("10pm", [(utc(4, 21, month=12), None)], True),
        ])


if __name__ == "__main__":
    unittest.main()
