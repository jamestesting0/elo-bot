import sys
import traceback
from datetime import datetime
from typing import Optional

import interactions as ipy

from elo_bot.config.ids import BOT_ID, ELO_BLACKLIST_ROLE, MAIN_GUILD
from elo_bot.db import Player, Queue, ServerState
from elo_bot.features.matches.lifecycle import get_district_options, initiate_match
from elo_bot.features.matches.occupancy import is_player_occupied, unfinished_opponents
from elo_bot.features.matches.queued_districts import start_district_selection
from elo_bot.features.tokens.queue_items import is_boosted_attempt, reserve_queue_items
from elo_bot.features.queue.policy import (
    QUEUE_OPERATION_LOCK,
    QUEUE_TIER_AGED,
    QUEUE_TIER_MIXED,
    QUEUE_TIER_NORMAL,
    QUEUE_TIER_PRIORITY,
    QUEUE_TIERS,
    allows_rematch,
    pair_limit,
)
from elo_bot.features.queue.state import (
    QueueOutcome,
    QueueOutcomeStatus,
    add_player_to_queue,
    get_closest_elo_difference,
    get_last_opponent,
    get_match_queue,
    is_autoqueue_active,
    normalize_queue_timestamps,
    promote_due_players,
    reconcile_queue_memberships,
    remove_player_from_queue,
)


async def find_opponent(player: Player, last_opponent: Optional[str], candidates: list[Player],
                        max_elo_diff: int, allow_rematch: bool, queue: Queue | None = None, *,
                        token_attempt: str | None = None, excluded: frozenset[str] = frozenset()) -> Optional[Player]:
    attempts = queue.token_attempts if queue is not None else {}
    player_boosted = is_boosted_attempt(token_attempt or attempts.get(player.user_id))
    for candidate in candidates:
        if (player.user_id == candidate.user_id or candidate.user_id in excluded
                or abs(player.elo - candidate.elo) > max_elo_diff):
            continue

        candidate_last_opponent_id = await get_last_opponent(candidate)
        can_rematch = (allow_rematch and not player_boosted
                       and not is_boosted_attempt(attempts.get(candidate.user_id)))
        if not can_rematch and (candidate_last_opponent_id == player.user_id or last_opponent == candidate.user_id):
            continue

        if queue is not None and await is_player_occupied(str(candidate.user_id)):
            remove_player_from_queue(queue, candidate)
            await queue.save_changes()
            continue

        return candidate

    return None


async def find_queue_opponent(player: Player, own_tier: int, last_opponent: Optional[str], queue: Queue, *,
                              token_attempt: str | None = None,
                              excluded: frozenset[str] = frozenset()) -> Optional[Player]:
    candidates = sorted(queue.players, key=lambda x: abs(x.elo - player.elo))
    return await find_opponent(player, last_opponent, candidates, pair_limit(own_tier, queue.tier),
                               allows_rematch(own_tier, queue.tier), queue, token_attempt=token_attempt,
                               excluded=excluded)


async def match_with_best_queue(bot: ipy.Client, player: Player, own_tier: int, last_opponent: Optional[str],
                                queues: list[Queue], *, token_attempt: str | None = None,
                                home_queue: Queue | None = None, excluded: frozenset[str] = frozenset()) -> bool:
    """Pair `player` with the closest eligible opponent in `queues`; equal gaps keep the earlier queue."""
    matches: list[tuple[int, Queue, Player]] = []

    for queue in queues:
        opponent = await find_queue_opponent(player, own_tier, last_opponent, queue, token_attempt=token_attempt,
                                             excluded=excluded)
        if opponent:
            matches.append((abs(opponent.elo - player.elo), queue, opponent))

    if not matches:
        return False

    _, queue, opponent = min(matches, key=lambda match: match[0])

    async def remove_matched_players() -> None:
        changed = [queue]
        if home_queue is not None:
            remove_player_from_queue(home_queue, player)
            if home_queue is not queue:
                changed.append(home_queue)
        remove_player_from_queue(queue, opponent)
        for changed_queue in changed:
            await changed_queue.save_changes()

    own_selection = home_queue.district_selections.get(str(player.user_id)) if home_queue is not None else None
    selections = (own_selection, queue.district_selections.get(str(opponent.user_id)))
    attempts = (token_attempt, queue.token_attempts.get(opponent.user_id))
    token_kwargs = {"token_attempts": attempts} if any(attempts) else {}
    if any(selection is not None for selection in selections):
        await initiate_match(bot, player, opponent, on_inserted=remove_matched_players,
                             queue_selections=selections, **token_kwargs)
    else:
        await initiate_match(bot, player, opponent, on_inserted=remove_matched_players, **token_kwargs)
    return True


async def run_queue_matching_trigger(bot: ipy.Client):
    now = datetime.now().timestamp()
    queues = {tier: await get_match_queue(tier) for tier in QUEUE_TIERS}
    await reconcile_queue_memberships(list(queues.values()))

    await promote_due_players(queues, now)
    await match_players(bot, queues)


async def match_players(bot: ipy.Client, queues: dict[int, Queue]) -> None:
    """Older tiers choose first; each waiting player takes the closest eligible opponent from any tier."""
    for queue in queues.values():
        normalize_queue_timestamps(queue)
    ordered = [queues[tier] for tier in QUEUE_TIERS]

    for home_queue in ordered:
        for player in list(home_queue.players):
            if player not in home_queue.players:
                continue
            if await is_player_occupied(str(player.user_id)):
                remove_player_from_queue(home_queue, player)
                await home_queue.save_changes()
                continue
            last_opponent_id = await get_last_opponent(player)
            await match_with_best_queue(bot, player, home_queue.tier, last_opponent_id, ordered,
                                        token_attempt=home_queue.token_attempts.get(player.user_id),
                                        home_queue=home_queue,
                                        excluded=frozenset(await unfinished_opponents(player.user_id)))

    for queue in ordered:
        await queue.save_changes()


async def queue_player(
        bot: ipy.Client,
        author: ipy.Member | ipy.User,
        priority: bool = False,
        *, district_picker: bool = False,
) -> QueueOutcome:
    async with QUEUE_OPERATION_LOCK:
        if isinstance(author, ipy.Member) and author.has_role(ELO_BLACKLIST_ROLE):
            return QueueOutcome(QueueOutcomeStatus.BLACKLISTED)

        if isinstance(author, ipy.User):
            guild = await bot.fetch_guild(MAIN_GUILD)
            member_obj = await guild.fetch_member(str(author.id))
            if member_obj.has_role(ELO_BLACKLIST_ROLE):
                return QueueOutcome(QueueOutcomeStatus.BLACKLISTED)

        if (await ServerState.current()).queue_disabled:
            return QueueOutcome(QueueOutcomeStatus.DISABLED)

        player = await Player.find_one(Player.user_id == str(author.id))
        if not player or getattr(player, "tag", None) == "":
            return QueueOutcome(QueueOutcomeStatus.UNREGISTERED)

        queues = {tier: await get_match_queue(tier) for tier in QUEUE_TIERS}
        await reconcile_queue_memberships(list(queues.values()))
        now = datetime.now().timestamp()
        await promote_due_players(queues, now)

        for queue in queues.values():
            if player.user_id in [queued_player.user_id for queued_player in queue.players]:
                return QueueOutcome(QueueOutcomeStatus.ALREADY_QUEUED,
                                    selection=queue.district_selections.get(player.user_id))

        player_occupied = await is_player_occupied(str(author.id))
        if player_occupied:
            return QueueOutcome(QueueOutcomeStatus.OCCUPIED, player_occupied)

        last_opponent_id = await get_last_opponent(player)
        token_attempt, boost = await reserve_queue_items(player)
        token_kwargs = {"token_attempt": token_attempt} if token_attempt else {}
        # A ranked match and a challenge can run together, but never twice against the same opponent.
        token_kwargs["excluded"] = frozenset(await unfinished_opponents(player.user_id))

        tier0_queue = queues[QUEUE_TIER_AGED]
        tier1_queue = queues[QUEUE_TIER_MIXED]
        tier2_queue = queues[QUEUE_TIER_PRIORITY]
        tier3_queue = queues[QUEUE_TIER_NORMAL]

        # The Aged and Mixed ranges cover every joiner's own range, so the joiner's tier is not needed yet.
        if await match_with_best_queue(bot, player, QUEUE_TIER_NORMAL, last_opponent_id, [tier0_queue], **token_kwargs):
            return QueueOutcome(QueueOutcomeStatus.MATCHED)

        if await match_with_best_queue(bot, player, QUEUE_TIER_NORMAL, last_opponent_id, [tier1_queue], **token_kwargs):
            return QueueOutcome(QueueOutcomeStatus.MATCHED)

        stored_priority = bool(player.priority)
        requested_priority = False
        if priority:
            closest_elo_diff = await get_closest_elo_difference(player)
            requested_priority = closest_elo_diff is not None and closest_elo_diff > 100

        initial_tier = QUEUE_TIER_PRIORITY if stored_priority or requested_priority else QUEUE_TIER_NORMAL
        effective_tier = max(QUEUE_TIER_MIXED, initial_tier - boost)
        use_priority_queue = effective_tier < QUEUE_TIER_NORMAL

        if use_priority_queue:
            if await match_with_best_queue(
                bot,
                player,
                effective_tier,
                last_opponent_id,
                [tier2_queue, tier3_queue],
                **token_kwargs,
            ):
                if stored_priority:
                    player.priority = False
                    await player.save_changes()

                return QueueOutcome(QueueOutcomeStatus.MATCHED)
        elif await match_with_best_queue(bot, player, QUEUE_TIER_NORMAL, last_opponent_id, [tier2_queue],
                                         **token_kwargs):
            return QueueOutcome(QueueOutcomeStatus.MATCHED)

        if int(bot.user.id) != BOT_ID:
            add_player_to_queue(tier1_queue, player, now)
            if token_attempt:
                tier1_queue.token_attempts[player.user_id] = token_attempt
            selection = None
            if district_picker:
                selection = start_district_selection(
                    player, get_district_options(player.elo < 1200, player.capital_peak_enabled),
                )
                tier1_queue.district_selections[str(player.user_id)] = selection
            await tier1_queue.save_changes()
            return QueueOutcome(QueueOutcomeStatus.BETA_QUEUED, selection=selection)

        if not use_priority_queue and await match_with_best_queue(
                bot, player, QUEUE_TIER_NORMAL, last_opponent_id, [tier3_queue], **token_kwargs):
            return QueueOutcome(QueueOutcomeStatus.MATCHED)

        target_queue = queues[effective_tier]
        add_player_to_queue(target_queue, player, now)
        if token_attempt:
            target_queue.token_attempts[player.user_id] = token_attempt
        selection = None
        if district_picker:
            selection = start_district_selection(
                player, get_district_options(player.elo < 1200, player.capital_peak_enabled),
            )
            target_queue.district_selections[str(player.user_id)] = selection
        await target_queue.save_changes()

        if use_priority_queue:
            if stored_priority:
                player.priority = False
                await player.save_changes()

        return QueueOutcome(QueueOutcomeStatus.QUEUED, selection=selection)


async def autoqueue_completed_match_participants(
        bot: ipy.Client,
        token: str,
        participant_ids: tuple[str, ...],
) -> bool:
    """Queue each participant whose autoqueue is active; False when any attempt failed (it is reported here)."""
    now = int(datetime.now().timestamp())
    succeeded = True
    for participant_id in participant_ids:
        try:
            player = await Player.find_one(Player.user_id == participant_id)
            if not player or not is_autoqueue_active(player.auto_queue, now):
                continue

            guild = await bot.fetch_guild(MAIN_GUILD)
            member = await guild.fetch_member(participant_id)
            await queue_player(bot, member, priority=False)
        # This is the terminal automation boundary: a participant-specific Discord,
        # database, or queue-core failure is reported without undoing finalization.
        except Exception:  # noqa: BROAD_EXCEPT_OK
            print(f"Terminal autoqueue failed for match {token}, participant {participant_id}.", file=sys.stderr)
            traceback.print_exc()
            succeeded = False
    return succeeded
