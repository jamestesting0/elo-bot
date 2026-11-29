import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from elo_bot.features.queue import matching
from elo_bot.features.queue.policy import QUEUE_TIER_AGED


class TestQueueSweepProgress(unittest.IsolatedAsyncioTestCase):
    async def run_sweep(self, ratings, *, occupied=()):
        players = [SimpleNamespace(user_id=str(i), elo=rating) for i, rating in enumerate(ratings)]
        queue = SimpleNamespace(
            players=players, tier=QUEUE_TIER_AGED, entered_at={}, district_selections={}, token_attempts={},
            save_changes=AsyncMock(),
        )
        pairs = []

        async def insert(_bot, left, right, *, on_inserted):
            pairs.append((left.user_id, right.user_id))
            await on_inserted()

        with patch.multiple(
            matching,
            initiate_match=AsyncMock(side_effect=insert),
            is_player_occupied=AsyncMock(side_effect=lambda user_id: user_id in occupied),
            get_last_opponent=AsyncMock(return_value=None),
        ):
            await matching.match_players(None, QUEUE_TIER_AGED, 250, queue=queue)
        return pairs, [p.user_id for p in queue.players]

    async def test_eligible_pair_is_not_stranded_behind_unmatched_oldest(self):
        self.assertEqual(await self.run_sweep([1000, 1600, 1640, 2000]), ([("1", "2")], ["0", "3"]))

    async def test_first_available_player_keeps_priority_and_cannot_pair_twice(self):
        self.assertEqual(await self.run_sweep([1400, 1350, 1420, 1410]), ([("0", "1"), ("2", "3")], []))

    async def test_sweep_does_not_let_occupied_candidates_block_later_pairs(self):
        self.assertEqual(
            await self.run_sweep([1000, 1600, 1620, 1640], occupied=("2",)),
            ([("1", "3")], ["0"]),
        )
