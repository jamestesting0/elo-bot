import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.ids import BOT_ID
from elo_bot.features.queue import matching, state
from elo_bot.features.queue.policy import (
    QUEUE_TIER_AGED,
    QUEUE_TIER_MIXED,
    QUEUE_TIER_NORMAL,
    QUEUE_TIER_PRIORITY,
    QUEUE_TIERS,
)
from elo_bot.features.queue.state import QueueOutcomeStatus


class QueuePairingCase(unittest.IsolatedAsyncioTestCase):
    """Drives join and matching runs through their public entry points with in-memory queues."""

    def setUp(self) -> None:
        self.queues = {
            tier: SimpleNamespace(tier=tier, players=[], entered_at={}, district_selections={}, token_attempts={},
                                  save_changes=AsyncMock())
            for tier in QUEUE_TIERS
        }
        self.pairs: list[tuple[str, str]] = []
        self.last_opponents: dict[str, str] = {}
        self.occupied: set[str] = set()
        self.unfinished: dict[str, set[str]] = {}
        self.bot = MagicMock()
        self.bot.user.id = BOT_ID

        async def insert(_bot, left, right, *, on_inserted, **_kwargs):
            self.pairs.append((left.user_id, right.user_id))
            await on_inserted()

        async def occupied(user_id, **_kwargs):
            return MagicMock() if user_id in self.occupied else None

        async def last_opponent(player):
            return self.last_opponents.get(player.user_id)

        async def get_queue(tier):
            return self.queues[tier]

        async def unfinished_opponents(user_id):
            return self.unfinished.get(user_id, set())

        for module, name, value in (
                (matching, "initiate_match", AsyncMock(side_effect=insert)),
                (matching, "is_player_occupied", AsyncMock(side_effect=occupied)),
                (matching, "get_last_opponent", AsyncMock(side_effect=last_opponent)),
                (matching, "unfinished_opponents", AsyncMock(side_effect=unfinished_opponents)),
                (matching, "get_match_queue", AsyncMock(side_effect=get_queue)),
                (state, "get_match_queue", AsyncMock(side_effect=get_queue)),
        ):
            self.enterContext(patch.object(module, name, new=value))

    @staticmethod
    def player(user_id: str, elo: int):
        return SimpleNamespace(user_id=user_id, elo=elo, priority=False, token_items_active=False, matches=[],
                               capital_peak_enabled=True, save_changes=AsyncMock())

    def wait(self, tier: int, user_id: str, elo: int, *, attempt: str | None = None):
        player = self.player(user_id, elo)
        queue = self.queues[tier]
        queue.players.append(player)
        queue.entered_at[user_id] = datetime.now().timestamp()
        if attempt:
            queue.token_attempts[user_id] = attempt
        return player

    async def sweep(self) -> list[tuple[str, str]]:
        await matching.run_queue_matching_trigger(self.bot)
        return self.pairs

    def waiting(self, tier: int) -> list[str]:
        return [player.user_id for player in self.queues[tier].players]

    async def join(self, user_id: str, elo: int, *, boost: int = 0):
        joiner = self.player(user_id, elo)
        member = MagicMock(spec=ipy.Member)
        member.id = int(user_id)
        member.has_role.return_value = False
        attempt = f"queue:boost:{user_id}" if boost else None
        player_model = MagicMock()
        player_model.find_one = AsyncMock(return_value=joiner)
        with (patch.object(matching, "Player", new=player_model),
              patch.object(matching, "ServerState", new=MagicMock(
                  current=AsyncMock(return_value=SimpleNamespace(queue_disabled=False)))),
              patch.object(matching, "reserve_queue_items", new=AsyncMock(return_value=(attempt, boost)))):
            return await matching.queue_player(self.bot, member, priority=False)


class TestQueueSweepProgress(QueuePairingCase):
    async def run_aged_sweep(self, ratings, *, occupied=()):
        for index, rating in enumerate(ratings):
            self.wait(QUEUE_TIER_AGED, str(index), rating)
        self.occupied = set(occupied)
        return await self.sweep(), self.waiting(QUEUE_TIER_AGED)

    async def test_eligible_pair_is_not_stranded_behind_unmatched_oldest(self):
        self.assertEqual(await self.run_aged_sweep([1000, 1600, 1640, 2000]), ([("1", "2")], ["0", "3"]))

    async def test_first_available_player_keeps_priority_and_cannot_pair_twice(self):
        # The oldest player picks first and takes the closest Elo; nobody is paired twice.
        self.assertEqual(await self.run_aged_sweep([1400, 1350, 1420, 1410]), ([("0", "3"), ("1", "2")], []))

    async def test_sweep_does_not_let_occupied_candidates_block_later_pairs(self):
        self.assertEqual(
            await self.run_aged_sweep([1000, 1600, 1620, 1640], occupied=("2",)),
            ([("1", "3")], ["0"]),
        )

    async def test_sweep_pairs_the_closest_elo_not_the_lowest(self):
        self.assertEqual(await self.run_aged_sweep([1500, 1420, 1490]), ([("0", "2")], ["1"]))


class TestCrossTierPairing(QueuePairingCase):
    async def test_players_in_different_tiers_pair_within_the_wider_range(self):
        self.wait(QUEUE_TIER_MIXED, "mixed", 1500)
        self.wait(QUEUE_TIER_PRIORITY, "priority", 1680)

        self.assertEqual(await self.sweep(), [("mixed", "priority")])

    async def test_players_with_an_unfinished_match_together_are_not_paired_again(self):
        self.wait(QUEUE_TIER_MIXED, "anchor", 1500)
        self.wait(QUEUE_TIER_MIXED, "challenger", 1530)
        self.wait(QUEUE_TIER_MIXED, "other", 1560)
        self.unfinished = {"anchor": {"challenger"}, "challenger": {"anchor"}}

        self.assertEqual(await self.sweep(), [("anchor", "other")])

    async def test_equal_gaps_go_to_the_older_tier_then_queue_order(self):
        cases = (
            ("tier", [(QUEUE_TIER_NORMAL, "normal", 1450), (QUEUE_TIER_MIXED, "mixed", 1550)], "mixed"),
            ("queue order", [(QUEUE_TIER_MIXED, "first", 1550), (QUEUE_TIER_MIXED, "second", 1450)], "first"),
        )
        for name, candidates, expected in cases:
            with self.subTest(name):
                self.setUp()
                self.wait(QUEUE_TIER_AGED, "anchor", 1500)
                for tier, user_id, elo in candidates:
                    self.wait(tier, user_id, elo)

                self.assertEqual(await self.sweep(), [("anchor", expected)])

    async def test_last_opponents_rematch_only_when_the_older_tier_is_mixed_without_boosts(self):
        cases = (
            ("mixed and normal", QUEUE_TIER_MIXED, QUEUE_TIER_NORMAL, None, True),
            ("aged and mixed", QUEUE_TIER_AGED, QUEUE_TIER_MIXED, None, False),
            ("boosted mixed and normal", QUEUE_TIER_MIXED, QUEUE_TIER_NORMAL, "queue:boost:paid", False),
        )
        for name, first_tier, second_tier, attempt, pairs in cases:
            with self.subTest(name):
                self.setUp()
                self.wait(first_tier, "first", 1500, attempt=attempt)
                self.wait(second_tier, "second", 1520)
                self.last_opponents = {"first": "second", "second": "first"}

                self.assertEqual(await self.sweep(), [("first", "second")] if pairs else [])


class TestTimedPromotion(QueuePairingCase):
    async def test_a_player_due_for_promotion_pairs_at_the_widened_range_in_the_same_run(self):
        self.wait(QUEUE_TIER_NORMAL, "older", 1500)
        self.queues[QUEUE_TIER_NORMAL].entered_at["older"] -= 3 * 3600 + 5
        self.wait(QUEUE_TIER_NORMAL, "newer", 1620)

        self.assertEqual(await self.sweep(), [("older", "newer")])


class TestJoinRanges(QueuePairingCase):
    async def test_join_uses_the_wider_of_the_two_ranges_against_a_normal_player(self):
        cases = (
            ("ordinary within 100", 0, 1100, QueueOutcomeStatus.MATCHED),
            ("ordinary at 101", 0, 1101, QueueOutcomeStatus.QUEUED),
            ("pro at 151", 1, 1151, QueueOutcomeStatus.QUEUED),
            ("ultra at 200", 2, 1200, QueueOutcomeStatus.MATCHED),
        )
        for name, boost, waiting_elo, expected in cases:
            with self.subTest(name):
                self.setUp()
                self.wait(QUEUE_TIER_NORMAL, "waiting", waiting_elo)

                outcome = await self.join("100", 1000, boost=boost)

                self.assertEqual(outcome.status, expected)

    async def test_join_does_not_promote_other_waiting_players(self):
        for user_id, elo in (("222", 1210), ("333", 1420), ("444", 1630)):
            self.wait(QUEUE_TIER_NORMAL, user_id, elo)

        outcome = await self.join("100", 1000)

        self.assertEqual(outcome.status, QueueOutcomeStatus.QUEUED)
        self.assertEqual(self.waiting(QUEUE_TIER_NORMAL), ["222", "333", "444", "100"])
        self.assertFalse(self.waiting(QUEUE_TIER_PRIORITY))

    async def test_join_serves_the_longest_waiting_tier_before_a_closer_player(self):
        self.wait(QUEUE_TIER_AGED, "aged", 1200)
        self.wait(QUEUE_TIER_NORMAL, "normal", 1010)

        outcome = await self.join("100", 1000)

        self.assertEqual(outcome.status, QueueOutcomeStatus.MATCHED)
        self.assertEqual(self.pairs, [("100", "aged")])


if __name__ == "__main__":
    unittest.main()
