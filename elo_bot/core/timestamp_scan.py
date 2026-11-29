import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from typing import Final, Literal
from zoneinfo import ZoneInfo

from elo_bot.core.timestamp_dates import TimestampInputError, parse_duration
from elo_bot.core.timestamp_input import normalize_timestamp_text
from elo_bot.core.timestamps import local_instants, resolve_timestamp_choices


type PlaceLookup = Callable[[str], tuple[tzinfo, ...]]
# "" means no zone is written; "writer" is "my time"; "readers" is "your time", which no single zone can show.
type WrittenZone = Literal["", "zone", "writer", "readers", "unclear"]

_S: Final = r"[^\S\n]"
_EASTERN, _CENTRAL, _MOUNTAIN, _PACIFIC = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"
# People write `EST` all year for New York time, so abbreviations name a region and follow its daylight saving.
_ABBREVIATIONS: Final = {
    "uk": "Europe/London", "bst": "Europe/London",
    "est": _EASTERN, "edt": _EASTERN, "et": _EASTERN, "eastern": _EASTERN,
    "cst": _CENTRAL, "cdt": _CENTRAL, "ct": _CENTRAL, "central": _CENTRAL,
    "mst": _MOUNTAIN, "mdt": _MOUNTAIN, "mt": _MOUNTAIN, "mountain": _MOUNTAIN,
    "pst": _PACIFIC, "pdt": _PACIFIC, "pt": _PACIFIC, "pacific": _PACIFIC,
    "akst": "America/Anchorage", "akdt": "America/Anchorage", "hst": "Pacific/Honolulu", "brt": "America/Sao_Paulo",
    "western european": "Europe/Lisbon", "central european": "Europe/Berlin", "central europe": "Europe/Berlin",
    "eastern european": "Europe/Athens", "eastern europe": "Europe/Athens",
    "cet": "Europe/Berlin", "cest": "Europe/Berlin", "eet": "Europe/Athens", "eest": "Europe/Athens",
    "msk": "Europe/Moscow", "ist": "Asia/Kolkata", "pkt": "Asia/Karachi", "ict": "Asia/Bangkok", "wib": "Asia/Jakarta",
    "sgt": "Asia/Singapore", "hkt": "Asia/Hong_Kong", "pht": "Asia/Manila", "jst": "Asia/Tokyo", "kst": "Asia/Seoul",
    "awst": "Australia/Perth", "acst": "Australia/Adelaide", "acdt": "Australia/Adelaide",
    "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "aet": "Australia/Sydney",
    "nzst": "Pacific/Auckland", "nzdt": "Pacific/Auckland", "nzt": "Pacific/Auckland",
    "adt": "America/Halifax", "atlantic": "America/Halifax", "wet": "Europe/Lisbon", "sast": "Africa/Johannesburg",
    "wat": "Africa/Lagos", "cat": "Africa/Maputo", "eat": "Africa/Nairobi", "gst": "Asia/Dubai",
    "myt": "Asia/Kuala_Lumpur", "art": "America/Argentina/Buenos_Aires",
}
# Written after a time, these name several zones at once: AST is Atlantic or Arabia time, and EU, NA or OCE a region.
_UNCLEAR_ABBREVIATIONS: Final = frozenset({"ast", "eu", "na", "us", "oce", "sea", "asia"})
# These are ordinary chat words in lowercase (`9pm et al`, `let's eat`); only the capitalized forms name a zone.
_CAPITALIZED_ONLY: Final = frozenset({"et", "ct", "mt", "pt", "wet", "wat", "cat", "eat", "art", "na", "us", "sea"})
# A region word followed by another word (`central asia`) names somewhere else.
_REGION_WORDS: Final = frozenset({"eastern", "central", "mountain", "pacific"})
# Gaming and continent regions span several zones, so "9pm EU time" cannot be placed.
_UNCLEAR_REGIONS: Final = frozenset({"us", "usa", "na", "eu", "europe", "european", "america", "american", "asia",
                                     "oce", "sea", "georgia", "washington"})
_WEAK_ABBREVIATION_LENGTH: Final = 4
_MAX_OFFSET_HOURS: Final = 14
_NIGHT_ENDS: Final = time(6)

_MARKUP: Final = re.compile(
    r"<(?:@[!&]?[0-9]+|#[0-9]+|t:-?[0-9]+(?::[a-z])?|/[^<>\n]+:[0-9]+|id:\w+)>|https?://\S+", re.IGNORECASE,
)
_CUSTOM_EMOJI: Final = re.compile(r"<a?:\w+:[0-9]+>")
_SPOILER: Final = re.compile(r"\|\|.+?\|\|", re.DOTALL)
# Only paired markers are formatting; a lone `*` after a number is Clash shorthand for stars (`at 3*`).
_EMPHASIS: Final = re.compile(r"(\*{1,3}|_{1,2}|`{1,3})(?=\S)(.+?)(?<=\S)\1")
_MARKERS: Final = re.compile(r"[*_`|]")
_CLOCK_BODY: Final = (
    r"(?:(?P<hour>[0-9]{1,2})(?::(?P<minute>[0-9]{2})(?::(?P<second>[0-9]{2}))?|h(?P<french>[0-9]{2}))?"
    rf"(?P<oclock>{_S}?o'?{_S}?clock)?"
    rf"(?:{_S}?(?P<meridiem>[ap])\.?m\.?)?"
    r"|(?P<word>noon|midnight))"
    r"(?:-?ish)?"
    r"(?![\w%]|[.,:][0-9])"
)
_CLOCK: Final = re.compile(rf"(?<![\w.:/#+$£€]){_CLOCK_BODY}")
# `9pm/10pm EST` lists two times; elsewhere a slash before a number is a date or rating (`3/4`, `9/10`).
_CLOCK_AFTER_SLASH: Final = re.compile(_CLOCK_BODY)
_SLASH: Final = re.compile(rf"{_S}*/{_S}*")
_WEEKDAY: Final = r"(?:monday|mon|tuesday|tues|tue|wednesday|weds|wed|thursday|thurs|thur|thu|friday|fri|saturday|sat|sunday|sun)"
_MONTH: Final = (r"(?:january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|august|aug"
                 r"|september|sept|sep|october|oct|november|nov|december|dec)")
_ORDINAL: Final = r"[0-9]{1,2}(?:st|nd|rd|th)?"
_YEAR: Final = rf"(?:,?{_S}[0-9]{{4}})?"
_DAY: Final = (
    rf"(?:day{_S}after{_S}tomorrow|day{_S}before{_S}yesterday|today|tdy|tonight|tonite|tomorrow|tmrw|tmrrw|tmr|tomoz"
    rf"|yesterday|yday|(?:this|next|last){_S}{_WEEKDAY}|{_WEEKDAY}(?:{_S}(?:this|next|last){_S}week)?"
    rf"|{_MONTH}\.?{_S}{_ORDINAL}{_YEAR}|{_ORDINAL}{_S}(?:of{_S})?{_MONTH}\.?{_YEAR}"
    rf"|[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}|[0-9]{{1,2}}/[0-9]{{1,2}}(?:/[0-9]{{4}})?)"
)
_PERIOD: Final = r"(?:morning|afternoon|evening|night)"
_BEFORE: Final = re.compile(
    rf"(?:(?<![\w'/-])(?:(?P<day>{_DAY})(?:{_S}(?P<day_period>{_PERIOD}))?"
    rf"|this{_S}(?P<this_period>morning|afternoon|evening)),?{_S}*)?"
    rf"(?:(?P<connector>(?<![\w'])(?:at|around|from|between)|@|~)(?:{_S}around)?{_S}*)?\Z"
)
_AFTER: Final = re.compile(
    rf",?{_S}+(?:on{_S}+)?(?P<day>{_DAY})(?:{_S}(?P<day_period>{_PERIOD}))?(?![\w/])"
    rf"|{_S}+(?:in{_S}the{_S}(?P<period>morning|afternoon|evening)|at{_S}(?P<night>night)"
    rf"|this{_S}(?P<this_period>morning|afternoon|evening))(?!\w)"
)
_ABBREVIATION_PATTERN: Final = "|".join(
    _S.join(map(re.escape, name.split()))
    for name in sorted(_ABBREVIATIONS.keys() | _UNCLEAR_ABBREVIATIONS, key=len, reverse=True)
)
_OWN_ZONE: Final = rf"(?:local{_S}+)?(?:time{_S}*zone|time|tz)"
_ZONE: Final = re.compile(
    rf",?{_S}*(?P<paren>[(\[])?(?:(?P<offset>(?:utc|gmt)(?:{_S}?[+\-−]{_S}?[0-9]{{1,2}}(?::?[0-9]{{2}})?)?)"
    rf"|(?P<abbreviation>{_ABBREVIATION_PATTERN})(?P<suffix>{_S}(?:standard{_S}|daylight{_S}|summer{_S})?time)?"
    rf"|(?:in{_S}+)?(?P<owner>my|your|ur){_S}+{_OWN_ZONE})(?(paren)[)\]])(?![\w'])"
)
# "what's 9pm in your time zone?" anywhere on a line means the line's times are meant for each reader's zone.
_READERS_ZONE: Final = re.compile(rf"(?<![\w'])(?:your|ur){_S}+{_OWN_ZONE}(?![\w'])")
_OFFSET: Final = re.compile(rf"(?:utc|gmt){_S}?([+\-−]){_S}?([0-9]{{1,2}})(?::?([0-9]{{2}}))?")
_PLACE: Final = re.compile(rf"{_S}+(?P<place>[a-z]+(?:{_S}[a-z]+){{0,2}}){_S}time(?![\w'])")
_NEXT_WORD: Final = re.compile(rf"{_S}+[a-z]")
_RANGE: Final = re.compile(rf"{_S}*[-–—~]{_S}*|{_S}+(?:to|till|til|until|thru|through){_S}+")
_AND: Final = re.compile(rf"{_S}+and{_S}+")
# A plain number such as `at 9` is a time only when punctuation, the end, or one of these words follows it;
# a noun, unit or emoji (`at 9 stars`, `at 3⭐`) makes it a count.
_FOLLOW: Final = re.compile(
    rf"{_S}*(?:\Z|\n|[?!.,;:)\]}}\"'>]|(?:and|or|but|then|so|if|ok|okay|works?|is|sounds?|would|could|should|can"
    rf"|maybe|pls|please|plz|lol|we|i|you|u|my|your|ur|our|their|good|fine|after|before|until|till|when)(?![\w']))"
)
_DURATION_PART: Final = (rf"(?:[0-9]{{1,3}}|an?|[a-z]+(?:-[a-z]+)?){_S}*"
                         rf"(?:hours?|hrs?|h|minutes?|mins?|m)(?![a-z])")
_DURATION: Final = rf"{_DURATION_PART}(?:,?{_S}*(?:and{_S}+)?{_DURATION_PART})?"
_DELAY: Final = re.compile(
    rf"(?<![\w'])in{_S}+(?P<ahead>half{_S}an{_S}hour|{_DURATION})(?!\w)"
    rf"|(?<![\w'])(?P<from_now>{_DURATION}){_S}+from{_S}+now(?!\w)"
)
_PAST: Final = re.compile(rf"(?<![\w'])(?:took|finished|completed|done|did|lasted|ended)(?:{_S}+[a-z']+)?{_S}+\Z")
_LIST_GAP: Final = re.compile(rf"{_S}*(?:,|/|&|or|and|,{_S}*(?:or|and)){_S}*")
_CONTEXT_CONNECTORS: Final = frozenset({"at", "@", "around", "~"})
_PERIOD_MERIDIEM: Final = {"morning": "a", "afternoon": "p", "evening": "p"}
_NIGHT_PERIODS: Final = frozenset({"night", "tonight"})
_CONTEXT_WINDOW: Final = 40


@dataclass(frozen=True, slots=True)
class TimePhrase:
    text: str
    day: str | None = None
    starts: tuple[time, ...] = ()
    ends: tuple[time, ...] = ()
    zone: tzinfo | None = None
    written: WrittenZone = ""
    delay: timedelta | None = None
    at_night: bool = False

    @property
    def needs_zone(self) -> bool:
        return self.delay is None and self.written in {"", "writer"}

    @property
    def zone_unclear(self) -> bool:
        return self.delay is None and self.written == "unclear"


@dataclass(frozen=True, slots=True)
class TimeSpan:
    start: datetime
    end: datetime | None = None


@dataclass(frozen=True, slots=True)
class TimeResolution:
    spans: tuple[TimeSpan, ...]
    dated: bool


@dataclass(frozen=True, slots=True)
class _Clock:
    times: tuple[time, ...]
    written_hour: int = 0
    has_meridiem: bool = False
    is_bare: bool = False
    is_word: bool = False

    @property
    def needs_context(self) -> bool:
        return self.is_bare or self.is_word


@dataclass(frozen=True, slots=True)
class _Zone:
    end: int
    written: WrittenZone
    zone: tzinfo | None = None
    # A lowercase abbreviation such as `ist` may be a word (`9 ist gut`), so it cannot make a plain number a time.
    is_weak: bool = False


@dataclass(frozen=True, slots=True)
class _Found:
    start: int
    end: int
    phrase: TimePhrase


def _blank(match: re.Match[str], fill: str = " ") -> str:
    return fill * len(match[0])


def _shown(text: str) -> str:
    return " ".join(_MARKERS.sub("", text).split())


def _searchable(text: str) -> str:
    """Lowercase text with markup removed; every index still points at the same character of `text`."""
    text = _MARKUP.sub(_blank, text.replace("’", "'"))
    # A custom emoji such as a star after `at 3` is a unit, so it must not read as the end of the text.
    text = _CUSTOM_EMOJI.sub(lambda match: _blank(match, "¤"), text)
    # A spoiler hides its times on purpose, so converting them would reveal it.
    text = _SPOILER.sub(_blank, text)
    text = _EMPHASIS.sub(lambda match: f"{' ' * len(match[1])}{match[2]}{' ' * len(match[1])}", text)
    return "".join(character.lower() if len(character.lower()) == 1 else character for character in text)


def _clock(match: re.Match[str]) -> _Clock | None:
    if word := match["word"]:
        return _Clock((time(12) if word == "noon" else time(0),), is_word=True)
    hour_text = match["hour"]
    hour, minute, second = int(hour_text), int(match["minute"] or match["french"] or 0), int(match["second"] or 0)
    if minute > 59 or second > 59:
        return None
    if meridiem := match["meridiem"]:
        if not 1 <= hour <= 12:
            return None
        clock = time(hour % 12 + (12 if meridiem == "p" else 0), minute, second)
        return _Clock((clock,), written_hour=hour, has_meridiem=True)
    if hour > 23:
        return None
    is_bare = not (match["minute"] or match["french"] or match["oclock"])
    if match["french"] or hour == 0 or hour > 12 or hour_text.startswith("0"):
        return _Clock((time(hour, minute, second),), written_hour=hour, is_bare=is_bare)
    # Chat rarely says whether `9` or `7:30` is morning or evening, unlike a leading zero or a 24-hour hour.
    return _Clock((time(hour % 12, minute, second), time(hour % 12 + 12, minute, second)),
                  written_hour=hour, is_bare=is_bare)


def _with_period(clock: _Clock, period: str | None) -> _Clock:
    if period is None or len(clock.times) == 1:
        return clock
    morning, evening = clock.times
    if period in _NIGHT_PERIODS:
        # `tonight at 1` is after midnight; `tonight at 9` is the evening.
        return replace(clock, times=(morning if morning < _NIGHT_ENDS else evening,))
    if morning.hour == 0:
        return clock
    return replace(clock, times=(morning if _PERIOD_MERIDIEM[period] == "a" else evening,))


def _with_end_meridiem(start: _Clock, end: _Clock) -> _Clock:
    """Read `7-9pm` as 19:00-21:00 and `11-1pm` as 11:00-13:00."""
    if len(start.times) == 1 or not end.has_meridiem:
        return start
    morning, evening = start.times
    same_half, other_half = (evening, morning) if end.times[0].hour >= 12 else (morning, evening)
    return replace(start, times=(same_half if same_half < end.times[0] else other_half,))


def _zone_at(text: str, clean: str, position: int, places: PlaceLookup) -> _Zone | None:
    if written := _ZONE.match(clean, position):
        if owner := written["owner"]:
            return _Zone(written.end(), "writer" if owner == "my" else "readers")
        if written["offset"]:
            return _offset_zone(written)
        abbreviation = " ".join(written["abbreviation"].split())
        typed = text[written.start("abbreviation"):written.end("abbreviation")]
        continues = not written["suffix"] and _NEXT_WORD.match(clean, written.end())
        is_word = (abbreviation in _CAPITALIZED_ONLY and not typed.isupper()
                   or abbreviation in _REGION_WORDS and continues
                   # German `um 21:00 ist gut`; Indian time is written `9pm IST` or ends the phrase.
                   or abbreviation == "ist" and not typed.isupper() and continues)
        if not is_word:
            if abbreviation in _UNCLEAR_ABBREVIATIONS:
                return _Zone(written.end(), "unclear")
            is_weak = len(abbreviation) <= _WEAK_ABBREVIATION_LENGTH and not typed.isupper()
            return _Zone(written.end(), "zone", ZoneInfo(_ABBREVIATIONS[abbreviation]), is_weak=is_weak)
    if place := _PLACE.match(clean, position):
        name = " ".join(place["place"].split())
        zones = () if name in _UNCLEAR_REGIONS else places(name)
        if len(zones) == 1:
            return _Zone(place.end(), "zone", zones[0])
        # A capitalized name such as "Texas time" is a place the lookup does not know, not the writer's zone.
        typed = text[place.start("place"):place.end("place")]
        if zones or name in _UNCLEAR_REGIONS or name.split()[0] in _REGION_WORDS or typed[0].isupper():
            return _Zone(place.end(), "unclear")
    return None


def _offset_zone(written: re.Match[str]) -> _Zone:
    offset = _OFFSET.fullmatch(written["offset"])
    if offset is None:
        return _Zone(written.end(), "zone", UTC)
    sign, hours, minutes = offset[1], int(offset[2]), int(offset[3] or 0)
    if hours > _MAX_OFFSET_HOURS or minutes > 59:
        # `22:00 UTC-23:00` is a range in UTC, not an offset of 23 hours.
        return _Zone(written.start("offset") + 3, "zone", UTC)
    delta = timedelta(hours=hours, minutes=minutes)
    return _Zone(written.end(), "zone", timezone(-delta if sign in "-−" else delta) if delta else UTC)


def _same_zone(first: _Zone, second: _Zone) -> bool:
    return (first.zone, first.written) == (second.zone, second.written)


def _clock_phrase(text: str, clean: str, match: re.Match[str], floor: int, places: PlaceLookup,
                  *, allow_range: bool) -> _Found | None:
    start = _clock(match)
    if start is None:
        return None
    before = _BEFORE.search(clean, max(floor, match.start() - _CONTEXT_WINDOW), match.start())
    day, connector = before["day"], before["connector"]
    period = before["day_period"] or before["this_period"]
    if before["this_period"]:
        day = "today"
    position = last_clock_end = match.end()
    zone = _zone_at(text, clean, position, places)
    if zone:
        position = zone.end

    end = None
    separator = _RANGE.match(clean, position) or (_AND.match(clean, position) if connector == "between" else None)
    if allow_range and separator and (end_match := _CLOCK.match(clean, separator.end())):
        end = _clock(end_match)
        end_zone = _zone_at(text, clean, end_match.end(), places) if end else None
        if end and not (zone and end_zone and not _same_zone(zone, end_zone)):
            position = last_clock_end = end_match.end()
            if end_zone:
                position, zone = end_zone.end, end_zone
        else:
            end = None
    if (after := _AFTER.match(clean, position)) and not (after["day"] and day):
        day = day or after["day"]
        period = after["day_period"] or after["period"] or after["night"] or after["this_period"] or period
        if after["this_period"]:
            day = "today"
        position = after.end()
        if zone is None and (zone := _zone_at(text, clean, position, places)):
            position = zone.end
    if day in {"tonight", "tonite"}:
        period = period or "tonight"
    if end and start.is_bare and end.is_bare and end.written_hour <= start.written_hour and not (day or period or zone):
        return None  # `at 4-3` is a score; `tonight 11-1` is a range

    has_context = bool(day or zone and not zone.is_weak or period or connector in _CONTEXT_CONNECTORS)
    if start.needs_context and not has_context and not (end and not end.needs_context):
        return None
    last = end or start
    if last.is_bare and position == last_clock_end and not _FOLLOW.match(clean, position):
        return None

    start, end = _with_period(start, period), _with_period(end, period) if end else None
    if end:
        start = _with_end_meridiem(start, end)
    if day:
        day = normalize_timestamp_text(re.sub(rf"\.|{_S}of(?={_S})", "", day))
        # Nobody says "this Friday" for a Friday already past, so it means the next one like a plain weekday.
        day = day.removeprefix("this ")
    phrase = TimePhrase(
        text=_shown(text[before.start():position]), day=day, starts=start.times,
        ends=end.times if end else (), zone=zone.zone if zone else None, written=zone.written if zone else "",
        # "Friday at midnight" ends Friday, like "Friday night at 1" falls early on Saturday.
        at_night=bool(day) and (period in _NIGHT_PERIODS or start.is_word and start.times == (time(0),)),
    )
    return _Found(before.start(), position, phrase)


def _delays(text: str, clean: str) -> list[_Found]:
    found = []
    for delay in _DELAY.finditer(clean):
        if _PAST.search(clean, max(0, delay.start() - _CONTEXT_WINDOW), delay.start()):
            continue
        try:
            duration = parse_duration(normalize_timestamp_text(delay["ahead"] or delay["from_now"]))
        except TimestampInputError:
            continue
        phrase = TimePhrase(_shown(text[delay.start():delay.end()]), delay=timedelta(seconds=duration.seconds))
        found.append(_Found(delay.start(), delay.end(), phrase))
    return found


def _share_list_context(clean: str, found: list[_Found]) -> list[TimePhrase]:
    """Apply one written zone and day across a list such as `Friday 9pm or 10pm EST`."""
    phrases = [item.phrase for item in found]
    listed = [index for index in range(len(found) - 1)
              if _LIST_GAP.fullmatch(clean, found[index].end, found[index + 1].start)]
    for index in reversed(listed):
        later = phrases[index + 1]
        if phrases[index].written == "" and later.written in {"zone", "readers", "unclear"} and later.delay is None:
            phrases[index] = replace(phrases[index], zone=later.zone, written=later.written)
    for index in listed:
        earlier = phrases[index]
        if phrases[index + 1].day is None and earlier.day is not None and phrases[index + 1].delay is None:
            phrases[index + 1] = replace(phrases[index + 1], day=earlier.day, at_night=earlier.at_night)
    return [phrase for phrase in phrases if phrase.written != "readers"]


def _for_readers_on_their_line(clean: str, item: _Found) -> _Found:
    if item.phrase.written != "":
        return item
    line_start, line_end = clean.rfind("\n", 0, item.start) + 1, clean.find("\n", item.end)
    if _READERS_ZONE.search(clean, line_start, len(clean) if line_end == -1 else line_end):
        return replace(item, phrase=replace(item.phrase, written="readers"))
    return item


def find_time_phrases(text: str, places: PlaceLookup) -> tuple[TimePhrase, ...]:
    """Find the times in chat text, preferring to miss an unclear number over inventing a time.

    `places` returns the zones a place name such as "London" or "Germany" can mean.
    """
    clean = _searchable(text)
    found = _delays(text, clean)

    def phrase_at(match: re.Match[str], floor: int) -> _Found | None:
        result = (_clock_phrase(text, clean, match, floor, places, allow_range=True)
                  or _clock_phrase(text, clean, match, floor, places, allow_range=False))
        if result and not any(item.start < result.end and result.start < item.end for item in found):
            found.append(result)
            return result
        return None

    for match in _CLOCK.finditer(clean):
        if any(item.start <= match.start() < item.end for item in found):
            continue
        result = phrase_at(match, max((item.end for item in found if item.end <= match.start()), default=0))
        while result and (slash := _SLASH.match(clean, result.end)) and (
                listed := _CLOCK_AFTER_SLASH.match(clean, slash.end())):
            result = phrase_at(listed, slash.end())
    found.sort(key=lambda item: item.start)
    return tuple(_share_list_context(clean, [_for_readers_on_their_line(clean, item) for item in found]))


def written_zone(name: str) -> tzinfo | None:
    """The zone an abbreviation such as `EST` or `IST` names in chat, read the same way as in messages."""
    key = _ABBREVIATIONS.get(" ".join(name.casefold().split()))
    return ZoneInfo(key) if key else None


def _local_date(instant: datetime, zone: tzinfo) -> date:
    return instant.astimezone(zone).date()


def _next_after(clock: time, sent_at: datetime, zone: tzinfo) -> datetime | None:
    today = _local_date(sent_at, zone)
    # Three days, because a clock time skipped by daylight saving tomorrow still exists the day after.
    for offset in range(3):
        for instant in local_instants(datetime.combine(today + timedelta(days=offset), clock), zone):
            if instant > sent_at:
                return instant
    return None


def _dated_starts(phrase: TimePhrase, sent_at: datetime, zone: tzinfo) -> tuple[datetime, ...]:
    instants: list[datetime] = []
    for clock in phrase.starts:
        after_midnight = phrase.at_night and clock < _NIGHT_ENDS
        # `Friday night at 1` happens early on Saturday, so find Friday first and move to the next morning.
        anchor_clock = time(23, 59, 59) if after_midnight else clock
        try:
            choices = resolve_timestamp_choices(f"{phrase.day} at {anchor_clock:%H:%M:%S}", sent_at, zone)
        except TimestampInputError:
            continue
        found = [choices.next_occurrence] if choices.next_occurrence else [
            candidate for candidate in choices.candidates if isinstance(candidate, datetime)
        ]
        if after_midnight:
            found = [instant for anchor in found for instant in local_instants(
                datetime.combine(_local_date(anchor, zone) + timedelta(days=1), clock), zone)]
        if len({_local_date(instant, zone) for instant in found}) > 1:
            # `03/04` reads as two dates, so only the clock time is certain.
            return ()
        instants.extend(found)
    if not instants:
        return ()
    first_day = min(_local_date(instant, zone) for instant in instants)
    same_day = sorted(instant for instant in instants if _local_date(instant, zone) == first_day)
    upcoming = [instant for instant in same_day if instant > sent_at]
    return tuple(upcoming if upcoming and len(upcoming) < len(same_day) else same_day)


def _end_after(start: datetime, ends: tuple[time, ...], zone: tzinfo) -> datetime | None:
    day = _local_date(start, zone)
    instants = [instant for clock in ends for local_day in (day, day + timedelta(days=1))
                for instant in local_instants(datetime.combine(local_day, clock), zone) if instant > start]
    return min(instants, default=None)


def resolve_time_phrase(phrase: TimePhrase, sent_at: datetime, fallback_zone: tzinfo | None) -> TimeResolution | None:
    """Place a phrase relative to when its message was sent; written zones win over `fallback_zone`.

    Returns None when the phrase has no usable zone or cannot be placed on the calendar.
    """
    if phrase.delay is not None:
        return TimeResolution((TimeSpan(sent_at + phrase.delay),), dated=True)
    zone = phrase.zone if phrase.written == "zone" else fallback_zone if phrase.needs_zone else None
    if zone is None:
        return None
    try:
        starts = _dated_starts(phrase, sent_at, zone) if phrase.day else ()
        dated = bool(starts)
        if not starts:
            upcoming = [instant for clock in phrase.starts if (instant := _next_after(clock, sent_at, zone))]
            if not upcoming:
                return None
            starts = (min(upcoming),)
        spans = tuple(TimeSpan(start, _end_after(start, phrase.ends, zone) if phrase.ends else None) for start in starts)
    except OverflowError:
        return None  # a date such as 9999-12-31 has no following day to carry a time to
    return TimeResolution(spans, dated)
