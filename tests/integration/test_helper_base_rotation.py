import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId
from pymongo.errors import PyMongoError

from elo_bot.db import BaseLayout, Match, Participant, Player
from elo_bot.db.player_models import HelperBasePool
from elo_bot.extensions.base.manage import renew_base_link
from elo_bot.features.hosting.live.helper_live import AutomaticLiveHost, host_live_automatically
from elo_bot.features.hosting.live.live_reservations import LiveStartReservations
from elo_bot.features.matches.attack_bases import choose_bases, choose_live_bases
from elo_bot.features.matches.base_history import HelperBaseHandoff
from elo_bot.features.results.recording import record_base_stats
from tests.integration._final_fixture import FinalMongoCase

DISTRICTS = ['Barbarian Camp', 'Balloon Lagoon', 'Dragon Cliffs']
POOL = 'Barbarian Camp:Good'


class TestHelperBaseRotation(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        for user in range(1, 10):
            await Player(id=str(user), user_id=str(user), tag=f'#P{user}', elo=1050, highest_elo=1050).insert()

    async def layout(self, link, *, age=1, builder=None, records=None, quality='Good', onboarding=True):
        now = datetime.now(UTC)
        return await BaseLayout(
            id=ObjectId.from_datetime(now - timedelta(days=age)), district=DISTRICTS[0], quality=quality,
            link=link, image_url=f'https://example.test/{link}', expiration_date=now.timestamp() + 86400,
            builder_id=builder, records=records or [], normal_helper_onboarding=onboarding,
        ).insert()

    async def match(self, player, opponent=9):
        return await Match(
            token=str(ObjectId()), matched_time=1, final_districts=DISTRICTS,
            primary_base_quality='Good', secondary_base_quality='Good',
            participants=[Participant(user_id=str(user), secondary_base_index=0) for user in (player, opponent)],
        ).insert()

    async def pick(self, match):
        player, opponent = [SimpleNamespace(id=p.user_id) for p in match.participants]
        return await choose_bases(match.token, player, opponent, True)

    async def test_pool_serves_three_fresh_turns_and_one_oldest_across_attackers(self):
        await self.layout('fresh')
        await self.layout('oldest', age=250, onboarding=False)
        drawn = [await self.pick(await self.match(player)) for player in range(1, 5)]

        self.assertEqual([m.participants[1].bases[0].link for m in drawn], ['fresh', 'fresh', 'fresh', 'oldest'])
        self.assertEqual((await HelperBasePool.get(POOL)).picks, 4)

    async def test_saved_draw_keeps_its_placement_after_a_round_trip(self):
        layout = await self.layout('moved')
        before = await self.pick(await self.match(1))
        await layout.set({"tier_history": [
            {"previous": "Good", "quality": "Great", "at": 1},
            {"previous": "Great", "quality": "Good", "at": 2},
        ]})
        after = await self.pick(await self.match(2))
        self.assertEqual((await Match.get(before.id)).normal_helper_assignments["1:0"].tier_revision, 0)
        self.assertEqual((await Match.get(after.id)).normal_helper_assignments["1:0"].tier_revision, 2)

    async def test_fresh_turn_gives_a_first_defense_then_finishes_the_closest_layout(self):
        await self.layout('unplayed')
        await self.layout('four', age=2, records=[['8', 3, 100]] * 4)
        await self.layout('nine', age=60, records=[['8', 3, 100]] * 9)
        await self.layout('ten', age=4, records=[['8', 3, 100]] * 10)
        await self.layout('legacy-unplayed', age=300, onboarding=False)

        first = await self.pick(await self.match(1))
        await record_base_stats({'1': ['3.100']}, first)
        second = await self.pick(await self.match(2))

        self.assertEqual(first.participants[1].bases[0].link, 'unplayed')
        self.assertEqual(second.participants[1].bases[0].link, 'nine')

    async def test_fresh_ties_rotate_waiting_layouts_before_results_arrive(self):
        await self.layout('older', age=2)
        await self.layout('younger')

        first = await self.pick(await self.match(1))
        second = await self.pick(await self.match(2))

        self.assertEqual([m.participants[1].bases[0].link for m in (first, second)], ['older', 'younger'])

    async def test_oldest_turn_picks_longest_wait_including_layouts_without_dated_defenses(self):
        await self.layout('never-played', age=300)
        await self.layout('overdue', age=270, records=[['8', 3, 100, datetime.now(UTC).timestamp() - 250 * 86400]])
        await HelperBasePool(id=POOL, picks=3).insert()

        assigned = await self.pick(await self.match(1))

        self.assertEqual(assigned.participants[1].bases[0].link, 'never-played')

    async def test_player_history_takes_precedence_over_fresh_priority(self):
        now = datetime.now(UTC).timestamp()
        await self.layout('fresh', records=[['1', 3, 100, now - 60]])
        await self.layout('older-encounter', age=75, onboarding=False, records=[['1', 3, 100, now - 86400]])
        await self.layout('unseen', age=100, onboarding=False)

        already_seen_fresh = await self.pick(await self.match(1))
        fresh_for_other_attacker = await self.pick(await self.match(2))
        with_unseen_already_assigned = await self.pick(await self.match(1))

        self.assertEqual(already_seen_fresh.participants[1].bases[0].link, 'unseen')
        self.assertEqual(fresh_for_other_attacker.participants[1].bases[0].link, 'fresh')
        self.assertEqual(with_unseen_already_assigned.participants[1].bases[0].link, 'older-encounter')

    async def test_handoff_survives_match_deletion_and_share_link_renewal(self):
        fresh = await self.layout('fresh')
        await self.layout('oldest', age=250, onboarding=False)
        assigned = await self.pick(await self.match(1))
        await HelperBaseHandoff(assigned, (0,)).record_attempt()
        await assigned.delete()
        self.assertTrue(await renew_base_link(fresh, 'renewed'))

        same_attacker = await self.pick(await self.match(1))
        different_attacker = await self.pick(await self.match(2))

        self.assertEqual(same_attacker.participants[1].bases[0].link, 'oldest')
        self.assertEqual(different_attacker.participants[1].bases[0].link, 'renewed')
        saved = await BaseLayout.get(fresh.id)
        self.assertEqual(saved.previous_links, ['fresh'])
        self.assertEqual(set(saved.normal_helper_handoffs), {'1'})

    async def test_delayed_handoff_uses_exposure_time_when_rotating_seen_bases(self):
        now = datetime.now(UTC).timestamp()
        await self.layout('delayed', age=8)
        waiting = await self.pick(await self.match(1))
        await waiting.set({'normal_helper_assignments.1:0.assigned_at': now - 7 * 86400})
        waiting = await Match.get(waiting.id)
        await self.layout('older-exposure', age=3, records=[['1', 3, 100, now - 2 * 86400]])

        await HelperBaseHandoff(waiting, (0,)).record_attempt()
        await waiting.delete()

        result = await self.pick(await self.match(1))
        self.assertEqual(result.participants[1].bases[0].link, 'older-exposure')

    async def test_handoff_retry_keeps_first_attempt_time_with_old_match_snapshot(self):
        layout = await self.layout('fresh')
        assigned = await self.pick(await self.match(1))
        first = datetime.now(UTC).timestamp() + 60
        handoff = HelperBaseHandoff(assigned, (0,))

        with patch('elo_bot.features.matches.base_history.time', side_effect=[first, first + 3600]):
            await handoff.record_attempt()
            await handoff.record_attempt()

        saved = await Match.get(assigned.id)
        self.assertEqual(saved.normal_helper_assignments['1:0'].first_handoff_attempt_at, first)
        self.assertEqual((await BaseLayout.get(layout.id)).normal_helper_handoffs, {'1': first})

    async def test_stale_handoff_does_not_stamp_a_new_assignment_of_the_same_base(self):
        layout = await self.layout('fresh')
        assigned = await self.pick(await self.match(1))
        later = assigned.normal_helper_assignments['1:0'].assigned_at + 60
        await Match.get_pymongo_collection().update_one(
            {'_id': assigned.id}, {'$set': {'normal_helper_assignments.1:0.assigned_at': later}},
        )

        await HelperBaseHandoff(assigned, (0,)).record_attempt()

        saved = await Match.get(assigned.id)
        self.assertIsNone(saved.normal_helper_assignments['1:0'].first_handoff_attempt_at)
        self.assertEqual((await BaseLayout.get(layout.id)).normal_helper_handoffs, {})

    async def test_handoff_history_write_failure_rolls_back_first_attempt(self):
        layout = await self.layout('fresh')
        assigned = await self.pick(await self.match(1))
        failed_layouts = MagicMock(wraps=BaseLayout.get_pymongo_collection(),
                                   bulk_write=AsyncMock(side_effect=PyMongoError('handoff history write failed')))
        handoff = HelperBaseHandoff(assigned, (0,))

        with patch.object(BaseLayout, 'get_pymongo_collection', return_value=failed_layouts):
            with self.assertRaisesRegex(PyMongoError, 'handoff history write failed'):
                await handoff.record_attempt()

        saved = await Match.get(assigned.id)
        self.assertIsNone(saved.normal_helper_assignments['1:0'].first_handoff_attempt_at)
        self.assertEqual((await BaseLayout.get(layout.id)).normal_helper_handoffs, {})

    async def test_unhanded_assignment_stops_blocking_the_attacker_after_cleanup(self):
        await self.layout('fresh')
        await self.layout('oldest', age=250, onboarding=False)
        assigned = await self.pick(await self.match(1))
        await assigned.delete()

        result = await self.pick(await self.match(1))

        self.assertEqual(result.participants[1].bases[0].link, 'fresh')

    async def test_scoring_a_saved_assignment_uses_its_layout_after_link_renewal(self):
        fresh = await self.layout('fresh')
        assigned = await self.pick(await self.match(1))
        self.assertTrue(await renew_base_link(fresh, 'renewed'))

        await record_base_stats({'1': ['3.100']}, assigned)

        recorded = (await BaseLayout.get(fresh.id)).records
        self.assertEqual([row[:3] for row in recorded], [['1', 3, 100]])

    async def test_live_pair_gives_only_eligible_layout_to_constrained_attacker(self):
        await self.layout('shared', age=2)
        await self.layout('built-by-two', builder='2')
        source = await self.match(1, 2)

        await choose_live_bases(source)

        saved = await Match.get(source.id)
        self.assertEqual([p.bases[0].link for p in saved.participants], ['shared', 'built-by-two'])
        self.assertEqual((await HelperBasePool.get(POOL)).picks, 2)

    async def test_live_shortage_leaves_both_new_slots_and_counter_unclaimed(self):
        await self.layout('only')
        source = await self.match(1, 2)
        ctx = MagicMock(send=AsyncMock())
        runtime = SimpleNamespace(bot=MagicMock())
        request = AutomaticLiveHost(
            match=source, clan=SimpleNamespace(tag='#CLAN'), host=MagicMock(), player1=MagicMock(),
            player2=MagicMock(), player1_elo=1050, player2_elo=1050, requested_by='helper',
            reservations=LiveStartReservations(side0=MagicMock(), side1=MagicMock(), clan=MagicMock()),
        )

        with (
            patch('elo_bot.features.hosting.live.helper_live.live_eligibility.clan_has_all_base_store_slots',
                  new=AsyncMock(return_value=True)),
            patch('elo_bot.features.hosting.live.helper_live.confirm_helper_availability', new_callable=AsyncMock) as eta,
        ):
            await host_live_automatically(runtime, ctx, request)

        saved = await Match.get(source.id)
        self.assertEqual([p.bases[0] for p in saved.participants], [None, None])
        self.assertIsNone(await HelperBasePool.get(POOL))
        self.assertIn('No base is available', ctx.send.await_args.args[0])
        eta.assert_not_awaited()

    async def test_concurrent_retries_save_one_selection_and_consume_one_turn(self):
        await self.layout('fresh')
        source = await self.match(1)

        async with asyncio.timeout(10):
            first, second = await asyncio.gather(self.pick(source), self.pick(source))

        saved = await Match.get(source.id)
        self.assertEqual(first.normal_helper_assignments, saved.normal_helper_assignments)
        self.assertEqual(second.normal_helper_assignments, saved.normal_helper_assignments)
        self.assertEqual((await HelperBasePool.get(POOL)).picks, 1)

    async def test_counter_write_failure_rolls_back_base_slot_and_recency(self):
        fresh = await self.layout('fresh')
        source = await self.match(1)
        failed_pool = MagicMock(wraps=HelperBasePool.get_pymongo_collection(),
                                update_one=AsyncMock(side_effect=PyMongoError('counter write failed')))

        with patch.object(HelperBasePool, 'get_pymongo_collection', return_value=failed_pool):
            with self.assertRaisesRegex(PyMongoError, 'counter write failed'):
                await self.pick(source)

        saved = await Match.get(source.id)
        self.assertIsNone(saved.participants[1].bases[0])
        self.assertEqual(saved.normal_helper_assignments, {})
        self.assertIsNone((await BaseLayout.get(fresh.id)).last_normal_helper_assignment)
        self.assertIsNone(await HelperBasePool.get(POOL))
