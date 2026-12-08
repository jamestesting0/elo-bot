import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch, ANY
import interactions as ipy
import asyncio

from elo_bot.features.queue.policy import (
    QUEUE_OPERATION_LOCK, QUEUE_TIER_AGED, QUEUE_TIER_MIXED, QUEUE_TIER_PRIORITY, QUEUE_TIER_NORMAL,
)
from elo_bot.config.ids import LVL1_ROLES, STAFF_ROLE
from elo_bot.db import Player, Queue, ServerState
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from tests._patch_sites import patch_sites
import elo_bot.extensions.match.queue as match_queue_module
import elo_bot.extensions.queue as queue_extension
from tests._match_commands_case import MatchCommandsCase


class TestMatchCommands(MatchCommandsCase):
    def test_district_options_follow_announced_groups_and_snapshotted_availability(self):
        # Given: every combination of snapshotted conditional-district availability
        first = ["Barbarian Camp", "Skeleton Park"]
        second = ["Balloon Lagoon", "Builder's Workshop", "Golem Quarry"]
        third = ["Dragon Cliffs", "Goblin Mines"]
        cases = [
            (False, False, [first, second, third]),
            (True, False, [first + ["Wizard Valley"], second, third]),
            (False, True, [first, second, third + ["Capital Peak"]]),
            (True, True, [first + ["Wizard Valley"], second, third + ["Capital Peak"]]),
        ]

        for wizard_available, peak_available, expected in cases:
            with self.subTest(wizard=wizard_available, peak=peak_available):
                # When: the shared selection helper builds the three groups
                actual = match_queue_module.get_district_options(wizard_available, peak_available)

                # Then: it returns the exact announced groups allowed by the snapshot
                self.assertEqual(actual, expected)

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_success_add_to_tier3(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)

        # Mock player
        mock_player_doc = MagicMock(spec=Player, token_items_active=False)
        mock_player_doc.user_id = "123"
        mock_player_doc.priority = False
        mock_player_doc.elo = 1000
        mock_player_doc.matches = []
        mock_player_doc.district_presets = [None, None, None]
        mock_player_doc.capital_peak_enabled = True
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)

        # Mock queues (tier 1, 2, 3)
        mock_queue_doc = MagicMock(spec=Queue, token_attempts={})
        mock_queue_doc.tier = QUEUE_TIER_NORMAL
        mock_queue_doc.players = []
        mock_queue_doc.entered_at = {}
        mock_queue_doc.district_selections = {}
        self.queue_docs[QUEUE_TIER_NORMAL] = mock_queue_doc
        mock_queue_doc.save_changes = AsyncMock()

        # Explicitly make find_one an AsyncMock that returns mock_queue_doc
        mock_queue.find_one = AsyncMock(return_value=mock_queue_doc)

        # Mock is_player_occupied
        mock_is_occupied.return_value = None

        # Execute
        await self.cog.match_queue.callback(ctx)

        # Verify
        ctx.defer.assert_called_once_with(ephemeral=True)
        # Should check if player added to tier 3 queue (normal)
        # Since we mocked find_one to return the same queue object, we check if append was called
        self.assertIn(mock_player_doc, mock_queue_doc.players)
        self.assertIn(mock_player_doc.user_id, mock_queue_doc.entered_at)
        mock_queue_doc.save_changes.assert_called()
        ctx.send.assert_called()
        self.assertIn("You are in the match-making queue and will be notified", ctx.send.call_args[0][0])

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_priority_adds_to_tier2_when_closest_over_100_without_eligible_match(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        player = self.make_player("123", 1000)
        far_player = self.make_player("456", 1201)
        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(QUEUE_TIER_MIXED)
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY)
        tier3 = self.make_queue(QUEUE_TIER_NORMAL, [far_player])

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)
        mock_player.find_one = AsyncMock(return_value=player)
        mock_player.find.return_value.project.return_value.to_list = AsyncMock(return_value=[far_player])
        mock_queue.find_one = AsyncMock(side_effect=[tier0, tier1, tier2, tier3])
        mock_is_occupied.return_value = None

        await self.cog.match_queue.callback(ctx, priority=True)

        self.assertIn(player, tier2.players)
        self.assertIn(player.user_id, tier2.entered_at)
        self.assertNotIn(player, tier3.players)
        tier2.save_changes.assert_called()
        ctx.send.assert_called()
        self.assertIn("You are in the match-making queue and will be notified", ctx.send.call_args[0][0])

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_priority_with_empty_queue_adds_to_tier3(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        player = self.make_player("123", 1000)
        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(QUEUE_TIER_MIXED)
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY)
        tier3 = self.make_queue(QUEUE_TIER_NORMAL)

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)
        mock_player.find_one = AsyncMock(return_value=player)
        mock_player.find.return_value.project.return_value.to_list = AsyncMock(return_value=[])
        mock_queue.find_one = AsyncMock(side_effect=[tier0, tier1, tier2, tier3])
        mock_is_occupied.return_value = None

        await self.cog.match_queue.callback(ctx, priority=True)

        self.assertIn(player, tier3.players)
        self.assertIn(player.user_id, tier3.entered_at)
        self.assertNotIn(player, tier2.players)
        tier3.save_changes.assert_called()
        ctx.send.assert_called()
        self.assertIn("You are in the match-making queue and will be notified", ctx.send.call_args[0][0])

    @patch('elo_bot.features.queue.matching.get_last_opponent')
    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_priority_closest_within_100_uses_normal_queue(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player, mock_get_last_opponent):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        player = self.make_player("123", 1000)
        recent_opponent = self.make_player("456", 1050)
        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(QUEUE_TIER_MIXED)
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY)
        tier3 = self.make_queue(QUEUE_TIER_NORMAL, [recent_opponent])

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)
        mock_player.find_one = AsyncMock(return_value=player)
        mock_player.find.return_value.project.return_value.to_list = AsyncMock(return_value=[recent_opponent])
        mock_queue.find_one = AsyncMock(side_effect=[tier0, tier1, tier2, tier3])
        mock_is_occupied.return_value = None
        mock_get_last_opponent.side_effect = [recent_opponent.user_id, None]

        await self.cog.match_queue.callback(ctx, priority=True)

        self.assertIn(player, tier3.players)
        self.assertIn(player.user_id, tier3.entered_at)
        self.assertNotIn(player, tier2.players)
        tier3.save_changes.assert_called()
        ctx.send.assert_called()
        self.assertIn("You are in the match-making queue and will be notified", ctx.send.call_args[0][0])

    @patch('elo_bot.features.queue.matching.initiate_match')
    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_priority_matches_immediately_within_150(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player, mock_initiate_match):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        player = self.make_player("123", 1000)
        opponent = self.make_player("456", 1130)
        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(QUEUE_TIER_MIXED)
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY)
        tier3 = self.make_queue(QUEUE_TIER_NORMAL, [opponent], {opponent.user_id: datetime.now().timestamp()})

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)
        mock_player.find_one = AsyncMock(return_value=player)
        mock_player.find.return_value.project.return_value.to_list = AsyncMock(return_value=[opponent])
        mock_queue.find_one = AsyncMock(side_effect=[tier0, tier1, tier2, tier3])
        mock_is_occupied.return_value = None

        async def insert_match(_bot, _player, _opponent, *, on_inserted):
            await on_inserted()

        mock_initiate_match.side_effect = insert_match

        await self.cog.match_queue.callback(ctx, priority=True)

        mock_initiate_match.assert_awaited_once_with(ANY, player, opponent, on_inserted=ANY)
        self.assertNotIn(opponent, tier3.players)
        self.assertNotIn(opponent.user_id, tier3.entered_at)
        tier3.save_changes.assert_called()
        self.assertIn("A match has been found", ctx.send.call_args[0][0])

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    @patch('elo_bot.features.queue.matching.is_player_occupied')
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_match_queue_already_in_queue(
            self, mock_server_state_current, mock_is_occupied, mock_queue, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        mock_server_state_current.return_value = MagicMock(queue_disabled=False)

        mock_player_doc = MagicMock(spec=Player, token_items_active=False)
        mock_player_doc.user_id = "123"
        mock_player_doc.priority = False
        mock_player_doc.elo = 1000
        mock_player_doc.matches = []
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)

        # Mock queue to contain player
        queues = [self.make_queue(tier) for tier in (
            QUEUE_TIER_AGED, QUEUE_TIER_MIXED, QUEUE_TIER_PRIORITY, QUEUE_TIER_NORMAL,
        )]
        queues[-1].players = [mock_player_doc]
        queues[-1].entered_at = {mock_player_doc.user_id: datetime.now().timestamp()}
        mock_queue.find_one = AsyncMock(side_effect=queues)

        # Execute
        await self.cog.match_queue.callback.func(self.cog, ctx)

        # Verify
        # Without a district card (autoqueue entries), the reply says how to leave instead.
        ctx.send.assert_called_with(
            f"{ERROR_EMOJI} You are already in the match-making queue. Run `/match dequeue` to leave.", ephemeral=True)

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    async def test_match_dequeue_acknowledges_before_waiting_for_the_queue_lock(self, mock_queue, mock_player):
        # Given: matchmaking holds the queue lock.
        deferred = asyncio.Event()
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.User)
        ctx.author.id = 123
        ctx.defer = AsyncMock(side_effect=lambda **_: deferred.set())
        ctx.send = AsyncMock()
        player = MagicMock(spec=Player, token_items_active=False)
        player.user_id = "123"
        mock_player.find_one = AsyncMock(return_value=player)
        mock_queue.find_one = AsyncMock(return_value=None)
        lock = asyncio.Lock()
        self.enterContext(patch.object(match_queue_module, "QUEUE_OPERATION_LOCK", lock))

        async with lock:
            # When
            task = asyncio.create_task(self.cog.match_dequeue.callback.func(self.cog, ctx))
            async with asyncio.timeout(5):
                await deferred.wait()
            # Then: the interaction is acknowledged while the lock is still held.
            ctx.defer.assert_awaited_once_with(ephemeral=True)
            mock_queue.find_one.assert_not_awaited()
        async with asyncio.timeout(5):
            await task
        ctx.send.assert_awaited_once()
        self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    async def test_match_dequeue_success(self, mock_queue, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.User)
        ctx.author.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # Mock player
        mock_player_doc = MagicMock(spec=Player, token_items_active=False)
        mock_player_doc.user_id = "123"
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)

        # Mock queue with player
        mock_queue_doc = MagicMock(spec=Queue, token_attempts={})
        mock_queue_doc.players = [mock_player_doc]
        mock_queue_doc.district_selections = {}
        mock_queue_doc.save_changes = AsyncMock()

        # Mock find_one to return queue for tier 1, then None for others
        mock_queue.find_one = AsyncMock(side_effect=[mock_queue_doc, None, None, None])

        # Execute
        await self.cog.match_dequeue(ctx)

        # Verify
        self.assertNotIn(mock_player_doc, mock_queue_doc.players)
        mock_queue_doc.save_changes.assert_called_once()
        ctx.send.assert_called_with(f"{SUCCESS_EMOJI} You have been removed from the match-making queue.", ephemeral=True)

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.extensions.match.queue.Queue', 'elo_bot.features.queue.state.Queue', 'elo_bot.features.queue.matching.Queue'))
    async def test_match_dequeue_not_in_queue(self, mock_queue, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author = MagicMock(spec=ipy.User)
        ctx.author.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # Mock player
        mock_player_doc = MagicMock(spec=Player, token_items_active=False)
        mock_player_doc.user_id = "123"
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)

        # Mock empty queues
        mock_queue_doc = MagicMock(spec=Queue, token_attempts={})
        mock_queue_doc.players = []
        mock_queue_doc.district_selections = {}
        mock_queue.find_one = AsyncMock(return_value=mock_queue_doc)

        # Execute
        await self.cog.match_dequeue.callback(ctx)

        # Verify
        ctx.send.assert_called_with(f"{ERROR_EMOJI} You are not currently in the match-making queue.", ephemeral=True)

    @patch.object(ServerState, "current", new=AsyncMock(return_value=MagicMock(queue_disabled=False)))
    @patch.object(ServerState, "update_fields", new_callable=AsyncMock)
    @patch('elo_bot.features.queue.matching.match_players')
    @patch_sites(('elo_bot.features.queue.state.get_match_queue', 'elo_bot.features.queue.matching.get_match_queue'))
    async def test_create_matches_promotes_15_hour_tier1_players_to_tier0(
            self, mock_get_match_queue, mock_match_players, mock_update_fields):
        now = datetime.now().timestamp()
        old_player = self.make_player("123", 1000)
        young_player = self.make_player("456", 1010)

        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(
            QUEUE_TIER_MIXED,
            [old_player, young_player],
            {
                old_player.user_id: now - 24 * 3600 - 1,
                young_player.user_id: now,
            },
        )
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY)
        tier3 = self.make_queue(QUEUE_TIER_NORMAL)
        queues = {
            QUEUE_TIER_AGED: tier0,
            QUEUE_TIER_MIXED: tier1,
            QUEUE_TIER_PRIORITY: tier2,
            QUEUE_TIER_NORMAL: tier3,
        }

        mock_get_match_queue.side_effect = lambda tier: queues[tier]
        mock_match_players.return_value = None
        await self.cog.create_matches.callback()

        self.assertIn(old_player, tier0.players)
        self.assertNotIn(old_player, tier1.players)
        self.assertIn(old_player.user_id, tier0.entered_at)
        self.assertIs(mock_match_players.await_args.args[1][QUEUE_TIER_AGED], tier0)
        mock_update_fields.assert_awaited_once_with(last_matching=ANY)

    @patch.object(ServerState, "current", new=AsyncMock(return_value=MagicMock(queue_disabled=False)))
    @patch.object(ServerState, "update_fields", new_callable=AsyncMock)
    @patch('elo_bot.features.queue.matching.match_players')
    @patch_sites(('elo_bot.features.queue.state.get_match_queue', 'elo_bot.features.queue.matching.get_match_queue'))
    async def test_create_matches_moves_only_players_due_for_promotion(
            self, mock_get_match_queue, mock_match_players, mock_update_fields):
        now = 2_000_000_000.0
        due_priority, fresh_priority = self.make_player("221", 1000), self.make_player("222", 1000)
        due_normal, fresh_normal = self.make_player("331", 1000), self.make_player("332", 1000)
        step = 3 * 3600

        tier0 = self.make_queue(QUEUE_TIER_AGED)
        tier1 = self.make_queue(QUEUE_TIER_MIXED)
        tier2 = self.make_queue(QUEUE_TIER_PRIORITY, [due_priority, fresh_priority],
                                {due_priority.user_id: now - step, fresh_priority.user_id: now - step + 1})
        tier3 = self.make_queue(QUEUE_TIER_NORMAL, [due_normal, fresh_normal],
                                {due_normal.user_id: now - step, fresh_normal.user_id: now - step + 1})
        queues = {
            QUEUE_TIER_AGED: tier0,
            QUEUE_TIER_MIXED: tier1,
            QUEUE_TIER_PRIORITY: tier2,
            QUEUE_TIER_NORMAL: tier3,
        }

        mock_get_match_queue.side_effect = lambda tier: queues[tier]
        mock_match_players.return_value = None
        with patch("elo_bot.features.queue.matching.datetime") as clock:
            clock.now.return_value.timestamp.return_value = now
            await self.cog.create_matches.callback()

        # Each player moves one tier after exactly three hours in it, and the new tier's clock starts now.
        self.assertEqual(tier1.players, [due_priority])
        self.assertEqual(tier2.players, [fresh_priority, due_normal])
        self.assertEqual(tier3.players, [fresh_normal])
        self.assertEqual((tier1.entered_at[due_priority.user_id], tier2.entered_at[due_normal.user_id]), (now, now))
        mock_update_fields.assert_awaited_once_with(last_matching=ANY)


class TestQueueView(unittest.IsolatedAsyncioTestCase):
    async def test_busy_tier_stays_within_the_field_limit_and_names_every_tier(self):
        players = [SimpleNamespace(user_id=str(100_000_000_000_000_000 + index), elo=1000 + index) for index in range(80)]
        queues = [SimpleNamespace(players=[], entered_at={}) for _ in range(4)]
        queues[QUEUE_TIER_NORMAL].players = players
        queues[QUEUE_TIER_NORMAL].entered_at = {player.user_id: 1_900_000_000.5 for player in players}
        guild = MagicMock(fetch_member=AsyncMock(side_effect=lambda user_id: None))
        ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        cog = queue_extension.QueueCommands(MagicMock())

        with patch.object(queue_extension, "Queue", MagicMock(find_one=AsyncMock(side_effect=queues))), \
                patch.object(queue_extension, "member_guild", new=AsyncMock(return_value=guild)), \
                patch.object(ServerState, "current", new=AsyncMock(return_value=SimpleNamespace(queue_disabled=False))):
            callback = queue_extension.QueueCommands.queue_view.callback
            await getattr(callback, "func", callback)(cog, ctx)

        fields = ctx.send.await_args.kwargs["embed"].fields
        self.assertEqual([field.name for field in fields], [
            "**Tier 0 · Aged · ±250 Elo**", "**Tier 1 · Mixed · ±200 Elo**",
            "**Tier 2 · Priority · ±150 Elo**", "**Tier 3 · Normal · ±100 Elo**",
        ])
        self.assertEqual({field.value for field in fields[:3]}, {"This queue is empty..."})
        lines = fields[3].value.split("\n")
        self.assertLessEqual(len(fields[3].value), 1024)
        self.assertEqual(lines[-1], f"*…and {80 - (len(lines) - 1)} more*")
        self.assertTrue(all(line.endswith(" · <t:1900000000:R>") for line in lines[:-1]))

    def view_patches(self, state, events):
        empty = SimpleNamespace(players=[], entered_at={})

        async def set_disabled(disabled):
            # As the conditional write: only a change from the opposite state is stored.
            self.assertTrue(QUEUE_OPERATION_LOCK.locked())
            if state.queue_disabled == disabled:
                return False
            state.queue_disabled = disabled
            events.append({"queue_disabled": disabled})
            return True

        async def find_queue(*_args, **_kwargs):
            events.append("read queue")
            return empty

        self.enterContext(patch.object(ServerState, "current", new=AsyncMock(return_value=state)))
        self.enterContext(patch.object(ServerState, "set_queue_disabled", new=set_disabled))
        self.enterContext(patch.object(queue_extension, "Queue", MagicMock(find_one=find_queue)))

    @staticmethod
    def toggle(payload) -> tuple[str, str]:
        [row] = payload["components"]
        [button] = row.components
        return button.label, button.custom_id

    async def test_view_shows_match_making_and_the_button_that_changes_it(self):
        for disabled, line, toggle in (
                (False, "**Match-making:** Enabled", ("Disable Match-making", "queue_matchmaking|disable")),
                (True, "**Match-making:** Disabled", ("Enable Match-making", "queue_matchmaking|enable"))):
            with self.subTest(disabled=disabled):
                self.view_patches(SimpleNamespace(queue_disabled=disabled), [])
                ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
                cog = queue_extension.QueueCommands(MagicMock())
                await cog.queue_view.callback.func(cog, ctx)
                self.assertEqual(ctx.send.await_args.kwargs["embed"].description, line)
                self.assertEqual(self.toggle(ctx.send.await_args.kwargs), toggle)

    async def test_toggle_saves_under_the_queue_lock_then_redraws_the_view(self):
        state, events = SimpleNamespace(queue_disabled=False), []
        self.view_patches(state, events)
        cog = queue_extension.QueueCommands(MagicMock())
        ctx = MagicMock(custom_id="queue_matchmaking|disable", edit_origin=AsyncMock())
        ctx.defer = AsyncMock(side_effect=lambda **_: events.append("defer"))

        await cog.queue_matchmaking_toggle.callback.func(cog, ctx)

        self.assertTrue(state.queue_disabled)
        # Deferred first: the redraw reads every tier and fetches its members.
        self.assertEqual(events[:2], ["defer", {"queue_disabled": True}])
        self.assertEqual(events[2:], ["read queue"] * 4)
        ctx.defer.assert_awaited_once_with(edit_origin=True)
        redrawn = ctx.edit_origin.await_args.kwargs
        self.assertEqual(redrawn["embed"].description, "**Match-making:** Disabled")
        self.assertEqual(self.toggle(redrawn), ("Enable Match-making", "queue_matchmaking|enable"))

        self.assertEqual(redrawn["content"], "")

        # An older view still offering Disable keeps match-making disabled and says it changed meanwhile.
        await cog.queue_matchmaking_toggle.callback.func(cog, ctx)
        self.assertTrue(state.queue_disabled)
        self.assertEqual(ctx.edit_origin.await_args.kwargs["content"],
                         f"{IMPORTANT_EMOJI} This changed since the panel opened.")

    async def test_toggle_reports_a_saved_change_when_the_view_cannot_refresh(self):
        state = SimpleNamespace(queue_disabled=False)
        self.view_patches(state, [])
        cog = queue_extension.QueueCommands(MagicMock())
        ctx = MagicMock(custom_id="queue_matchmaking|disable", defer=AsyncMock(), edit_origin=AsyncMock(
            side_effect=ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))))
        reply = self.enterContext(patch.object(queue_extension, "reply_privately", new=AsyncMock()))

        await cog.queue_matchmaking_toggle.callback.func(cog, ctx)

        self.assertTrue(state.queue_disabled)
        reply.assert_awaited_once_with(ctx, f"{IMPORTANT_EMOJI} Match-making is now disabled, but this view could not "
                                            "refresh. Run `/queue view` to see it.")

    async def test_toggle_requires_lvl1_on_any_view(self):
        cog = queue_extension.QueueCommands(MagicMock())
        [check] = cog.queue_matchmaking_toggle.checks
        for role, allowed in ((LVL1_ROLES[-1], True), (STAFF_ROLE, False)):
            with self.subTest(role=role):
                ctx = MagicMock(guild=MagicMock())
                ctx.author.has_role.side_effect = lambda *roles, role=role: role in roles
                self.assertEqual(await check(ctx), allowed)
