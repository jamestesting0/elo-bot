from collections.abc import Sequence
import re
from typing import TYPE_CHECKING, Final, Literal

if TYPE_CHECKING:
    from elo_bot.db import Match


MATCH_RESULT_ENTRY_COUNT: Final = 3
_MATCH_RESULT_ENTRY_PATTERN: Final = re.compile(
    r"(?P<stars>[0-9]+)\.(?P<destruction>[0-9]+)"
)


def is_valid_match_result_entry(value: str) -> bool:
    match = _MATCH_RESULT_ENTRY_PATTERN.fullmatch(value)
    if match is None:
        return False

    stars = int(match.group("stars"))
    destruction = int(match.group("destruction"))
    return 0 <= stars <= 3 and 0 <= destruction <= 100


def score_entry(stars: int | None, destruction: float | None) -> str | None:
    if stars is None or destruction is None or not destruction.is_integer():
        return None
    entry = f"{stars}.{int(destruction)}"
    return entry if is_valid_match_result_entry(entry) else None


def is_valid_complete_match_result(value: str, entry_count: int = MATCH_RESULT_ENTRY_COUNT) -> bool:
    entries = re.split(r"\r?\n", value)
    return (
        len(entries) == entry_count
        and all(is_valid_match_result_entry(entry) for entry in entries)
    )


def parse_partial_match_result(
        value: str | None,
        entry_count: int = MATCH_RESULT_ENTRY_COUNT,
) -> list[str] | None:
    """Parse up to `entry_count` lines of optional stars.destruction scores, padded to `entry_count`."""
    entries = (value or "").splitlines()
    if len(entries) > entry_count or any(entry and not is_valid_match_result_entry(entry) for entry in entries):
        return None
    return entries + [""] * (entry_count - len(entries))


def format_partial_match_result(results: Sequence[str | None]) -> str | None:
    """Format stored district scores for modal prefill, preserving internal blanks and dropping trailing ones."""
    entries = [score or "" for score in results]
    while entries and not entries[-1]:
        entries.pop()
    return "\n".join(entries) if entries else None


def is_match_decided(match: "Match") -> bool:
    """The match has its outcome: a recorded result, an official Final result or a completed auto-win."""
    if isinstance(getattr(match, "final_result_id", None), str):
        return True
    if getattr(match, "autowin_completed", False) is True:
        return True
    # Auto-wins from before autowin_winner_id existed were only marked is_autowin.
    if getattr(match, "is_autowin", False) is True and getattr(match, "autowin_winner_id", None) is None:
        return True
    if isinstance(getattr(match, "recorded_match_id", None), str):
        return True
    operation = getattr(match, "result_operation", None)
    return operation is not None and getattr(operation, "completed", False) is True


def is_match_finished(match: "Match", player: int | None = None) -> bool:
    if is_match_decided(match) or getattr(match, "final_superseded", False) is True:
        return True
    if getattr(match, "is_autowin", False) is True:
        return True

    participants = match.participants[player:player + 1] if player is not None else match.participants[:2]
    expected_count = 1 if player is not None else 2
    district_count = 7 if getattr(match, "format", None) == "elo_final_seven" else 3
    return len(participants) == expected_count and all(
        len(getattr(participant, "result", [])) == district_count and all(participant.result)
        for participant in participants
    )


type ResultDetectionType = Literal["Strict", "Relaxed"]
