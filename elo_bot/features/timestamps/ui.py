import re
from datetime import UTC, date, datetime
from typing import Final, assert_never
from zoneinfo import ZoneInfoNotFoundError

import interactions as ipy

from elo_bot.core.timestamp_dates import MONTH_NAMES, WEEKDAYS, TimestampInputError
from elo_bot.core.timestamp_input import correction_for, normalize_timestamp_text
from elo_bot.core.timestamps import (
    MAX_CHOICES, Candidate, autocomplete_expressions, local_instants, resolve_timestamp, resolve_timestamp_choices,
)
from elo_bot.db.timestamp_models import TimestampDraft
from elo_bot.features.timestamps.zones import TimeZone, load_zone


_SELECTED: Final = re.compile(r"([tdi])\|([^|]{1,19})\|([^|]+)")


def candidate_label(candidate: Candidate, zone: TimeZone, *, show_zone: bool = True) -> str:
    match candidate:
        case datetime():
            local = candidate.astimezone(zone)
            clock = local.strftime("%H:%M:%S" if local.second else "%H:%M")
            date_and_time = f"{_date_label(local.date())} · {clock}"
            if not show_zone and len(local_instants(local.replace(tzinfo=None), zone)) == 1:
                return date_and_time
            offset = local.strftime("%z")
            utc_offset = f"UTC{offset[:3]}:{offset[3:5]}"
            label = local.tzname()
            if label not in {"UTC", utc_offset}:
                label = f"{label} ({utc_offset})"
            return f"{date_and_time} · {label}"
        case date():
            return f"{_date_label(candidate)} · Add a time"
        case unreachable:
            assert_never(unreachable)


def _date_label(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()]}, {day.day} {MONTH_NAMES[day.month - 1][:3]} {day.year}"


def timestamp_choices(text: str, anchor: datetime, zone: TimeZone | None) -> list[ipy.SlashCommandChoice]:
    choices: list[ipy.SlashCommandChoice] = []
    seen: set[Candidate] = set()
    for expression in autocomplete_expressions(text):
        try:
            resolution = resolve_timestamp_choices(expression, anchor, zone or UTC)
        except TimestampInputError:
            continue
        if zone is None:
            value = expression if len(expression) <= 100 else text
            choices.append(ipy.SlashCommandChoice(name=f"{expression.capitalize()[:75]} · Select a time zone", value=value))
            continue
        for candidate in resolution.candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            match candidate:
                case datetime():
                    kind = "i" if resolution.elapsed else "t"
                    value = f"{kind}|{int(candidate.timestamp())}|{zone}"
                case date():
                    value = f"d|{candidate.isoformat()}|{zone}"
                case unreachable:
                    assert_never(unreachable)
            label = candidate_label(candidate, zone, show_zone=resolution.elapsed)
            if expression != text.strip().lower():
                label = f"{expression.capitalize()} · {label}"
            choices.append(ipy.SlashCommandChoice(name=label[:100], value=value))
    return choices[:MAX_CHOICES]


def submitted_candidates(expression: str, anchor: datetime, zone: TimeZone, *,
                         prefer_next: bool = False) -> tuple[Candidate, ...]:
    selected = _SELECTED.fullmatch(expression)
    if selected is None:
        try:
            resolution = resolve_timestamp_choices(expression, anchor, zone)
            if prefer_next and resolution.next_occurrence is not None:
                return (resolution.next_occurrence,)
            return resolution.candidates
        except TimestampInputError as error:
            correction = correction_for(normalize_timestamp_text(expression))
            if correction is None:
                raise
            try:
                resolve_timestamp(correction, anchor, zone)
            except TimestampInputError:
                raise error from None
            raise TimestampInputError(
                f"Did you mean `{correction}`? Select it in the `when` suggestions or enter the corrected text."
            ) from None
    kind, value, selected_zone = selected.groups()
    try:
        if kind == "d":
            return (date.fromisoformat(value),)
        instant = datetime.fromtimestamp(int(value), UTC)
        if kind == "i" or selected_zone == str(zone):
            return (instant,)
        clock_time = instant.astimezone(load_zone(selected_zone)).replace(tzinfo=None)
        candidates = local_instants(clock_time, zone)
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError) as error:
        raise TimestampInputError("That suggestion is invalid. Choose a new suggestion for `when`.") from error
    if not candidates:
        raise TimestampInputError("That clock time does not occur in the selected time zone. Choose another time.")
    return candidates


def candidate_prompt(draft: TimestampDraft, candidates: tuple[Candidate, ...]) -> tuple[str, ipy.Button | ipy.StringSelectMenu]:
    custom_id = f"timestamp_choose|{draft.id}|{draft.owner_id}"
    if len(candidates) == 1:
        return (f"Enter a time for **{_date_label(candidates[0])}**.",
                ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Enter Time", custom_id=custom_id))
    zone = load_zone(draft.zone)
    return "Choose a date or time for your timestamp.", ipy.StringSelectMenu(
        *(ipy.StringSelectOption(label=candidate_label(candidate, zone), value=str(index))
          for index, candidate in enumerate(candidates)),
        placeholder="🕒 Select a date or time",
        custom_id=custom_id,
    )
