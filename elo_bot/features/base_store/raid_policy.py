from collections.abc import Mapping, Sequence

from elo_bot.config.game import BASE_STORE_SLOTS, HOST_CLAN_CHOICES
from elo_bot.features.matches.timing import awaiting_scheduled_start, hosting_started
from elo_bot.features.results.operations import result_input_error
from elo_bot.core.match_results import is_match_finished
from elo_bot.db import Match


def _opponent_bases_skip_reason(match: Match, player: int) -> str | None:
    opponent = match.participants[1 - player]
    if opponent.submit_bases is None:
        return "opponent has not chosen whether to submit bases"
    if opponent.submit_bases and not all(opponent.bases):
        return "opponent bases incomplete"
    return None


def raid_storage_skip_reason(match: Match, player: int) -> str | None:
    if not match.thread or len(match.participants) != 2:
        return "no match thread"
    if not match.is_war:
        return "not a war match"
    if hosting_started(match, player):
        return "already started"
    if is_match_finished(match) or result_input_error(match) or any(match.participants[player].result):
        return "finished or results in progress"
    participant = match.participants[player]
    if participant.base_store is not None or participant.opponent_bases_stored:
        return "already stored"
    return _opponent_bases_skip_reason(match, player)


def raid_pair_skip_reason(match: Match) -> str | None:
    """A scheduled live match is stored as a pair: both players' bases in one clan."""
    if not match.thread or len(match.participants) != 2:
        return "no match thread"
    if hosting_started(match):
        return "already started"
    if match.is_war or not awaiting_scheduled_start(match, 0):
        return "not a scheduled live match"
    if (is_match_finished(match) or result_input_error(match)
            or any(any(participant.result) for participant in match.participants)):
        return "finished or results in progress"
    if any(participant.base_store is not None or participant.opponent_bases_stored
           for participant in match.participants):
        return "already stored"
    for player in (0, 1):
        if reason := _opponent_bases_skip_reason(match, player):
            return f"side {player + 1} {reason}"
    return None


def eligible_for_raid_storage(match: Match, player: int) -> bool:
    return raid_storage_skip_reason(match, player) is None


def select_storage_slot(
        match: Match,
        player: int,
        slot_map: Mapping[str, Sequence[str]],
        *,
        raid: bool = False,
) -> tuple[str, str] | None:
    """Prefer the side's scheduled host clan and a clan apart from the opponent's stored bases.

    Raid auto-store never shares the opponent's clan. For an unscheduled side it also leaves free slots in two
    configured clans for helpers; scheduled sides go first and may use those slots.
    """
    available = {str(choice.value): slot_map.get(str(choice.value), ()) for choice in HOST_CLAN_CHOICES}
    opponent_store = match.participants[1 - player].base_store
    opponent_clan = opponent_store.clan_tag if opponent_store else None
    preferred = match.scheduled_host_clans[player]
    keep_reserve = raid and not awaiting_scheduled_start(match, player)
    candidates = sorted(
        ((clan_tag, slot) for slot in BASE_STORE_SLOTS for clan_tag, slots in available.items() if slot in slots),
        key=lambda candidate: (candidate[0] == opponent_clan, candidate[0] != preferred),
    )
    for clan_tag, slot in candidates:
        if raid and clan_tag == opponent_clan:
            continue
        remaining_clans = sum(
            bool(free_slots) and (tag != clan_tag or len(free_slots) > 1)
            for tag, free_slots in available.items()
        )
        if not keep_reserve or remaining_clans >= 2:
            return clan_tag, slot
    return None
