from dataclasses import dataclass
from datetime import datetime
from typing import Final

import interactions as ipy

from elo_bot.core.timestamp_scan import TimeResolution, find_time_phrases, resolve_time_phrase
from elo_bot.features.timestamps.zones import TimeZone, place_zones


MAX_TIMES: Final = 10
CONVERT_ZONE: Final = "convert_times_zone"
CONVERT_PICK: Final = "convert_times_pick"
CONVERT_MODAL: Final = "convert_times_modal"
CONVERT_POST: Final = "convert_times_post"
_PHRASE_LENGTH: Final = 60


@dataclass(frozen=True, slots=True)
class TimeConversion:
    lines: tuple[str, ...]
    needs_zone: bool
    uses_fallback: bool
    hidden: int
    has_times: bool


def _stamp(instant: datetime, style: ipy.TimestampStyles) -> str:
    return ipy.Timestamp.fromdatetime(instant).format(style)


def _rendered(resolution: TimeResolution) -> str:
    style = ipy.TimestampStyles.LongDateTime if resolution.dated else ipy.TimestampStyles.ShortTime
    spans = " or ".join(
        _stamp(span.start, style) + (f" – {_stamp(span.end, ipy.TimestampStyles.ShortTime)}" if span.end else "")
        for span in resolution.spans
    )
    if resolution.dated and len(resolution.spans) == 1:
        spans += f" · {_stamp(resolution.spans[0].start, ipy.TimestampStyles.RelativeTime)}"
    return spans


def _quoted(phrase: str) -> str:
    phrase = phrase.replace("`", "'")
    if len(phrase) > _PHRASE_LENGTH:
        phrase = f"{phrase[:_PHRASE_LENGTH - 1]}…"
    return f"`{phrase}`"


def convert_times(content: str, sent_at: datetime, fallback: TimeZone | None) -> TimeConversion:
    """Convert the times in a message; times without a written zone use `fallback`."""
    phrases = find_time_phrases(content, place_zones)
    lines: list[str] = []
    needs_zone = uses_fallback = has_times = False
    for phrase in phrases[:MAX_TIMES]:
        if phrase.zone_unclear:
            lines.append(f"{_quoted(phrase.text)} → time zone unclear")
            continue
        if phrase.needs_zone and fallback is None:
            lines.append(f"{_quoted(phrase.text)} → needs a time zone")
            needs_zone = True
            continue
        if (resolution := resolve_time_phrase(phrase, sent_at, fallback)) is None:
            continue
        uses_fallback |= phrase.needs_zone
        has_times = True
        lines.append(f"{_quoted(phrase.text)} → {_rendered(resolution)}")
    return TimeConversion(tuple(lines), needs_zone, uses_fallback, max(0, len(phrases) - MAX_TIMES), has_times)


def conversion_content(conversion: TimeConversion, zone_label: str) -> str:
    notes = []
    if conversion.hidden:
        notes.append(f"*Showing the first {MAX_TIMES} times.*")
    if conversion.uses_fallback:
        notes.append(f"*Times without a time zone use {zone_label}.*")
    if conversion.needs_zone:
        notes.append("*Choose a time zone for times written without one.*")
    return "\n".join(conversion.lines) + ("\n\n" + "\n".join(notes) if notes else "")


def conversion_controls(message_id: int, owner_id: int, conversion: TimeConversion, zone_key: str,
                        own_zone: str | None) -> tuple[ipy.Button, ...]:
    target = f"{message_id}|{owner_id}"
    if not conversion.needs_zone:
        if not conversion.has_times:
            return ()  # only "time zone unclear" lines, which are not worth posting
        return (ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Post", custom_id=f"{CONVERT_POST}|{target}|{zone_key}"),)
    choose = ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Choose Time Zone", custom_id=f"{CONVERT_PICK}|{target}")
    if own_zone is None:
        return (choose,)
    mine = ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Use My Time Zone",
                      custom_id=f"{CONVERT_ZONE}|{target}|{own_zone}")
    return mine, choose
