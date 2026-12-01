from elo_bot.core.finals import FINAL_PICK_COUNT, FINAL_SEATS, FinalError, NODE_IDS, ROUND_NODES
from elo_bot.db.season_models import EloFinal, EloFinalMatch


def seeded_players(final: EloFinal) -> list[str]:
    return sorted(final.entrant_ids, key=lambda user: (
        final.seed_elo.get(user) is None, -(final.seed_elo.get(user) or 0), user,
    ))


def lineup_confirmed(final: EloFinal) -> bool:
    picks = final.opponent_picks
    if picks is None or not picks.seeds or picks.seeds != seeded_players(final):
        return False
    if picks.confirmed is not None:
        return picks.confirmed
    already_started = final.lineup_attempted or final.lineup_message_id or final.opponent_pick_prompts
    return bool(already_started or picks.closed)


def require_lineup_confirmation(final: EloFinal) -> None:
    if final.opponent_picks is not None and not lineup_confirmed(final):
        raise FinalError("Confirm the lineup in `/final dashboard` first.")


def opponent_picks_pending(final: EloFinal) -> bool:
    picks = final.opponent_picks
    return (final.active and final.state == "REGISTRATION" and len(final.entrant_ids) == FINAL_SEATS
            and picks is not None and not picks.closed and lineup_confirmed(final)
            and sum(turn.opponent is not None for turn in picks.turns) < FINAL_PICK_COUNT)


def automatic_pairs(final: EloFinal) -> dict[str, list[str | None]]:
    picks = final.opponent_picks
    opponents: list[str | None]
    if picks and picks.turns and lineup_confirmed(final):
        seeds = picks.seeds[:4]
        chosen = {turn.opponent for turn in picks.turns}
        remaining = iter(user for user in reversed(picks.seeds[4:]) if user not in chosen)
        opponents = [turn.opponent or next(remaining) for turn in picks.turns]
        opponents.append(next(remaining))
    else:
        ordered = seeded_players(final)
        if not 5 <= len(ordered) <= FINAL_SEATS:
            raise FinalError("Bracket creation requires 5 to 8 entrants.")
        seeds = ordered[:4]
        opponents = [None] * (FINAL_SEATS - len(ordered)) + list(reversed(ordered[4:]))
    return {node: [seeds[index], opponents[index]]
            for node, index in zip(NODE_IDS[:4], (0, 3, 1, 2), strict=True)}


def build_bracket(final: EloFinal, pairs: dict[str, list[str | None]]) -> dict[str, EloFinalMatch]:
    entrants = final.entrant_ids
    if not 5 <= len(entrants) <= 8 or set(pairs) != set(NODE_IDS[:4]):
        raise FinalError("Choose all four quarterfinal pairings for 5 to 8 entrants.")
    assigned = [user for pair in pairs.values() for user in pair if user is not None]
    if sorted(assigned) != sorted(entrants) or len(set(assigned)) != len(assigned):
        raise FinalError("Every entrant must appear exactly once.")
    if any(len(pair) != 2 or all(user is None for user in pair) for pair in pairs.values()):
        raise FinalError("Each pairing needs a player and an opponent or BYE.")
    byes = [next(user for user in pair if user is not None) for pair in pairs.values() if None in pair]
    if len(byes) != 8 - len(entrants):
        raise FinalError("The bye count does not match the entrant count.")
    nodes = {}
    for node_id in NODE_IDS[:4]:
        pair = pairs[node_id]
        bye = None in pair
        nodes[node_id] = EloFinalMatch(id=node_id, contestants=list(pair), bye=bye,
                                      winner=next(user for user in pair if user is not None) if bye else None,
                                      state="BYE" if bye else "READY")
    for node_id, feeders in (("SF1", ["QF1", "QF2"]), ("SF2", ["QF3", "QF4"]), ("F1", ["SF1", "SF2"])):
        nodes[node_id] = EloFinalMatch(id=node_id, feeders=feeders)
    advance_nodes(nodes)
    return nodes


def advance_nodes(nodes: dict[str, EloFinalMatch]) -> list[str]:
    changed = []
    for node_id in NODE_IDS[4:]:
        node = nodes[node_id]
        contestants = [nodes[feeder].winner for feeder in node.feeders]
        if contestants != node.contestants:
            had_play = node.first_actual_started_at is not None or node.result_id is not None
            node.contestants = contestants
            node.contestant_revision += 1
            node.result_id = None
            node.winner = None
            node.outcome = None
            node.match_id = None
            node.thread_id = None
            node.provisioning = False
            node.first_actual_started_at = None
            node.start_claim = None
            node.scheduled_times = [None, None]
            node.scheduled_is_war = None
            node.actual_started_at = None
            node.state = "NEEDS_MANAGER" if had_play else ("READY" if all(contestants) else "WAITING")
            changed.append(node_id)
        elif not node.winner and not node.result_id and node.state != "NEEDS_MANAGER":
            node.state = "READY" if all(contestants) else "WAITING"
    return changed


def round_started(final: EloFinal, round_name: str) -> bool:
    """Every playable pairing of the round has its match thread or a result."""
    return all(final.nodes[key].thread_id or final.nodes[key].winner
               for key in ROUND_NODES[round_name] if key in final.nodes and not final.nodes[key].bye)


def require_pairing_ready(final: EloFinal, node_id: str) -> EloFinalMatch:
    """A pairing can be played once the matches feeding it are decided, without waiting for the rest of its round."""
    if final.state in {"CANCELLING", "CANCELLED"}:
        raise FinalError("This Final was cancelled.")
    if final.repair_pending or not final.active or not final.nodes:
        raise FinalError("This Final is not ready. Use `/final recover` for pending work.")
    node = final.nodes.get(node_id)
    if node is None:
        raise FinalError("Choose a match from `/final bracket view`.")
    if any(not final.nodes[feeder].winner for feeder in node.feeders):
        raise FinalError("Both players of this pairing must be decided before it can start.")
    return node
