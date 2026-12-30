import unittest
import asyncio
from asyncio import Event, gather, wait_for
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Final
from unittest.mock import AsyncMock, MagicMock, patch

from beanie import PydanticObjectId
from beanie.odm.fields import ExpressionField
from beanie.odm.settings.document import DocumentSettings
from pymongo import ReturnDocument
from pymongo.errors import OperationFailure
import interactions as ipy

from elo_bot.core.finals import FinalError
from tests._contexts import PROMPT_CONFIRM, prompt_context
from elo_bot.extensions import match as match_module
import elo_bot.features.matches.occupancy as occupancy_module
from elo_bot.features.matches.occupancy import PlayerOccupied
from elo_bot.extensions.challenge import ChallengeCommands
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.features.matches.messages import SUBMIT_BASES_HINT
from elo_bot.features.queue.policy import AdmissionLock
from elo_bot.features.matches.challenges import (
    available_challenges,
    challenge_week,
    charge_challenge_slot,
    has_challenge_slot,
    weekly_challenge_balance,
)
from elo_bot.features.seasons.stats import RecordedStatsRow, SeasonWindow, StatsAccumulator
from elo_bot.db import Match, MatchPlayerStats, OverrideCode, Participant, Player, RecordedMatch, ServerState
from tests._patch_sites import patch_sites
from tests._result_retry_store import RESULTS, ResultRetryState


NOW: Final = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
WEEK: Final = 7 * 24 * 60 * 60
DISTRICTS: Final = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]


class TestChallengeLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch("elo_bot.extensions.challenge.CHALLENGE_ACCEPT_LOCK", new=asyncio.Lock()))
        for model in (Match, Player):
            self.enterContext(patch.object(model, "_document_settings", DocumentSettings(name=model.__name__)))
        self.enterContext(patch.object(Player, "user_id", ExpressionField("user_id"), create=True))
        self.enterContext(patch.object(Match, "token", ExpressionField("token"), create=True))
        self.sender = Player.model_construct(
            id="111", user_id="111", tag="#A", elo=1200, highest_elo=1200,
            matches=[self.record(1)], last_challenged=["", ""],
        )
        self.recipient = Player.model_construct(
            id="222", user_id="222", tag="#B", elo=1200, highest_elo=1200,
            matches=[self.record(1)], last_challenged=["", ""],
        )
        self.ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        self.ctx.author = MagicMock(id=111, mention="<@111>", send=AsyncMock())
        self.opponent = MagicMock(id=222, mention="<@222>", send=AsyncMock())
        for member in (self.ctx.author, self.opponent):
            member.has_role.return_value = False
        self.cog = ChallengeCommands(MagicMock())
        self.players = self.enterContext(patch.object(Player, "find_one", new_callable=AsyncMock))
        self.players.side_effect = [self.sender, self.recipient]
        self.enterContext(patch.object(ServerState, "current", new=AsyncMock(
            return_value=MagicMock(queue_disabled=False),
        )))
        self.override = self.enterContext(patch.object(OverrideCode, "is_valid", new=AsyncMock(return_value=False)))
        self.enterContext(patch.object(OverrideCode, "consume", new=AsyncMock(return_value=True)))
        self.occupancy = self.enterContext(patch("elo_bot.extensions.challenge.is_player_occupied",
                                                 new=AsyncMock(return_value=None)))
        self.enterContext(patch("elo_bot.extensions.challenge.datetime")).now.return_value = NOW
        self.enterContext(patch.object(Match, "find", return_value=MagicMock(to_list=AsyncMock(return_value=[]))))
        self.matches = self.enterContext(patch.object(Match, "find_one", new=AsyncMock(return_value=None)))
        self.persisted: list[Match] = []

        async def accept_in_memory(match: Match, now: datetime) -> None:
            # Stands in for the acceptance transaction; tests/integration/test_challenge_lifecycle.py runs it on MongoDB.
            recipient = match.participants[1]
            if recipient.confirmed:
                raise FinalError("This challenge is no longer awaiting acceptance.")
            sender = await Player.find_one({"user_id": match.participants[0].user_id})
            week = challenge_week(now)
            if not has_challenge_slot(sender.last_challenged, week):
                raise FinalError("The challenger has already used both challenges this week.")
            recipient.confirmed = True
            if match.confirmation_tracking:
                recipient.confirmed_at = now.timestamp()
                recipient.confirmation_method = "manual"
            await match.save_changes()
            sender.last_challenged = charge_challenge_slot(sender.last_challenged, week)
            await sender.save_changes()

        self.accept = self.enterContext(patch("elo_bot.extensions.challenge.accept_challenge",
                                              new=AsyncMock(side_effect=accept_in_memory)))

        async def insert(match: Match) -> Match:
            self.persisted.append(match.model_copy(deep=True))
            return match

        self.enterContext(patch.object(Match, "insert", new=insert))
        self.opponent.send.side_effect = lambda **_kwargs: self.assertEqual(len(self.persisted), 1)
        self.reset = self.enterContext(patch.object(type(self.cog.challenge_send.cooldown), "reset", new_callable=AsyncMock))

    @staticmethod
    def record(index: int, age: int = 60, challenge: bool = False) -> RecordedMatch:
        stats = MatchPlayerStats(stars=9, destruction=300, opponent_stars=9, opponent_destruction=300,
                                 opponent="333", elo_change=0, won=False)
        return RecordedMatch.model_construct(id=str(index), time=int(NOW.timestamp()) - age,
                                            is_challenge=challenge, players={"111": stats, "222": stats})

    async def send(self) -> None:
        callback = self.cog.challenge_send.callback
        await getattr(callback, "func", callback)(self.cog, self.ctx, self.opponent, *DISTRICTS)

    def assert_sent(self) -> None:
        self.assertEqual(len(self.persisted), 1)
        self.assertTrue(self.persisted[0].is_challenge)
        self.assertEqual([p.user_id for p in self.persisted[0].participants], ["111", "222"])
        self.opponent.send.assert_awaited_once()
        self.ctx.send.assert_awaited_once_with(f"{SUCCESS_EMOJI} Your challenge is successfully sent!", ephemeral=True)

    async def test_an_unfinished_ranked_match_does_not_block_sending_a_challenge(self) -> None:
        self.occupancy.side_effect = lambda user_id, challenge=False: (
            None if challenge else PlayerOccupied("You have an unfinished match in <#555>."))

        await self.send()

        self.assert_sent()

    async def test_a_recipient_with_another_pending_invitation_cannot_be_challenged(self) -> None:
        self.occupancy.side_effect = lambda user_id, challenge=False: (
            PlayerOccupied("busy") if challenge and user_id == "222" else None)

        await self.send()

        self.ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} <@222> already has a challenge in progress.",
                                               ephemeral=True)
        self.assertEqual(self.persisted, [])

    async def test_two_senders_racing_for_one_recipient_create_one_challenge(self) -> None:
        third = Player.model_construct(id="333", user_id="333", tag="#C", elo=1200, highest_elo=1200,
                                       matches=[self.record(1)], last_challenged=["", ""])
        third.matches[0].players["333"] = third.matches[0].players["111"]
        people = {"111": self.sender, "222": self.recipient, "333": third}
        self.players.side_effect = lambda query, **_kwargs: people[query["user_id"]]
        self.override.return_value = True
        consume = self.enterContext(patch.object(OverrideCode, "consume", new=AsyncMock(return_value=True)))
        self.opponent.send.side_effect = None

        async def challenge_occupancy(user_id, challenge=False):
            return PlayerOccupied("busy") if challenge and any(
                user_id in (p.user_id for p in match.participants) for match in self.persisted) else None

        self.occupancy.side_effect = challenge_occupancy
        # Both sends pass their first checks (the same-pair read is the last one) before either inserts.
        first_checks, both_checked = [], Event()

        async def same_pair_rows():
            first_checks.append(None)
            if len(first_checks) == 2:
                both_checked.set()
            if len(first_checks) <= 2:
                await wait_for(both_checked.wait(), timeout=2)
            return []

        Match.find.side_effect = lambda query, *_args, **_kwargs: MagicMock(to_list=AsyncMock(
            side_effect=same_pair_rows if "$all" in str(query.get("participants", "")) else AsyncMock(return_value=[])))
        # The first insert is held until the second send waits on the queue lock.
        second_waits = Event()

        class ObservedLock(AdmissionLock):
            async def acquire(self):
                if self.locked():
                    second_waits.set()
                return await super().acquire()

        record = Match.insert

        async def held_insert(match):
            await wait_for(second_waits.wait(), timeout=2)
            return await record(match)
        other_ctx = MagicMock(defer=AsyncMock(), send=AsyncMock(),
                              author=MagicMock(id=333, mention="<@333>", send=AsyncMock()))
        other_ctx.author.has_role.return_value = False
        callback = self.cog.challenge_send.callback
        send = getattr(callback, "func", callback)
        with patch("elo_bot.extensions.challenge.QUEUE_OPERATION_LOCK", new=ObservedLock()), \
                patch.object(Match, "insert", new=held_insert):
            await wait_for(gather(
                send(self.cog, self.ctx, self.opponent, *DISTRICTS, override_code="STAFFCODE0000000"),
                send(self.cog, other_ctx, self.opponent, *DISTRICTS, override_code="STAFFCODE0000000"),
            ), timeout=2)

        self.assertEqual(len(self.persisted), 1)
        consume.assert_awaited_once()
        refused = other_ctx if self.persisted[0].participants[0].user_id == "111" else self.ctx
        refused.send.assert_awaited_once_with(f"{ERROR_EMOJI} <@222> already has a challenge in progress.",
                                              ephemeral=True)

    async def test_a_pending_ranked_match_with_the_opponent_blocks_a_challenge(self) -> None:
        # The shared find mock also feeds the activity balance, so give both players spare normals.
        self.sender.matches = self.recipient.matches = [self.record(index) for index in range(1, 4)]
        pending = Match.model_construct(thread=None, participants=[Participant(user_id="111"),
                                                                   Participant(user_id="222")])
        Match.find.return_value = MagicMock(to_list=AsyncMock(return_value=[pending]))
        self.cog.bot.fetch_channel = AsyncMock(return_value=None)

        await self.send()

        self.ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You already have a pending match against <@222>.",
                                               ephemeral=True)
        self.assertEqual(self.persisted, [])

    async def test_an_unfinished_match_whose_thread_is_unavailable_still_blocks_a_challenge(self) -> None:
        self.sender.matches = self.recipient.matches = [self.record(index) for index in range(1, 4)]
        # Discord answers 404 for the thread, but storage says the match is unfinished.
        self.cog.bot.fetch_channel = AsyncMock(return_value=None)
        ongoing = Match.model_construct(thread="555", participants=[Participant(user_id="111"),
                                                                    Participant(user_id="222")])
        Match.find.return_value = MagicMock(to_list=AsyncMock(return_value=[ongoing]))

        await self.send()

        self.assertIn("You already have an ongoing match against <@222>", self.ctx.send.await_args.args[0])
        self.assertEqual(self.persisted, [])

    async def test_only_an_undecided_match_with_the_opponent_blocks_a_new_challenge(self) -> None:
        # The 🔴 rename can lag or fail, so a recorded match with a still-green thread no longer counts as ongoing.
        self.sender.matches = self.recipient.matches = [self.record(index) for index in range(1, 4)]
        thread = MagicMock()
        thread.name = "🟢 Player A vs. Player B"
        self.cog.bot.fetch_channel = AsyncMock(return_value=thread)
        ongoing = Match.model_construct(thread="555", participants=[Participant(user_id="111"),
                                                                    Participant(user_id="222")])
        Match.find.return_value = MagicMock(to_list=AsyncMock(return_value=[ongoing]))
        await self.send()
        self.assertIn("You already have an ongoing match against <@222>", self.ctx.send.await_args.args[0])
        self.assertEqual(self.persisted, [])

        Match.find.return_value = MagicMock(to_list=AsyncMock(return_value=[
            ongoing.model_copy(update={"recorded_match_id": "recorded"})]))
        self.players.side_effect = [self.sender, self.recipient]
        self.ctx.send.reset_mock()
        await self.send()
        self.assert_sent()

    async def test_ineligible_player_is_rejected_before_storage(self) -> None:
        for sender in (True, False):
            for normals, challenges in ((0, 0), (1, 1), (1, 2)):
                with self.subTest(sender=sender, normals=normals, challenges=challenges):
                    # Given: one participant has used all of their recent normal matches.
                    history = [self.record(i + 1) for i in range(normals)]
                    history += [self.record(normals + i + 1, challenge=True) for i in range(challenges)]
                    (self.sender if sender else self.recipient).matches = history
                    (self.recipient if sender else self.sender).matches = [self.record(1)]
                    self.players.side_effect = [self.sender, self.recipient]
                    self.ctx.send.reset_mock()
                    self.reset.reset_mock()
                    # When: the actual send callback checks both participants.
                    await self.send()
                    # Then: no challenge or invitation exists, and the exact failed eligibility is visible.
                    subject = "You need" if sender else "<@222> needs"
                    action = "send" if sender else "receive"
                    self.ctx.send.assert_awaited_once_with(
                        f"{ERROR_EMOJI} {subject} an unused normal ranked match from the past "
                        f"7 days to {action} a challenge. Available challenges: `0`. "
                        "Buy Challenge Override in `/tokens shop`.",
                        ephemeral=True,
                    )
                    self.assertEqual(self.persisted, [])
                    self.opponent.send.assert_not_awaited()
                    self.reset.assert_awaited_once_with(self.ctx)

    async def test_consecutive_challenges_are_allowed_with_enough_normal_matches(self) -> None:
        # Given: both players have 3 normal matches and 2 challenges, with a challenge last.
        history = [self.record(i) for i in range(1, 4)] + [self.record(i, challenge=True) for i in (4, 5)]
        self.sender.matches = history
        self.recipient.matches = history
        # When: they send another challenge.
        await self.send()
        # Then: the committed invitation succeeds without consuming either acceptance allowance.
        self.assert_sent()
        self.assertEqual((self.sender.last_challenged, self.recipient.last_challenged), (["", ""], ["", ""]))

    async def test_new_challenge_tracks_challenger_at_matching_time(self) -> None:
        await self.send()
        match = self.persisted[0]
        self.assertTrue(match.confirmation_tracking)
        self.assertEqual(match.matched_time, NOW.timestamp())
        self.assertEqual(match.participants[0].confirmed_at, match.matched_time)
        self.assertEqual(match.participants[0].confirmation_method, "ready")
        self.assertIsNone(match.participants[1].confirmed_at)
        self.assertIsNone(match.participants[1].confirmation_method)

    async def test_failed_dm_fallback_returns_a_purchased_override(self) -> None:
        self.opponent.send.side_effect = ipy.errors.Forbidden(SimpleNamespace(status=403, reason="DM closed"))
        channel = MagicMock(send=AsyncMock(side_effect=ipy.errors.HTTPException(
            SimpleNamespace(status=400, reason="Message rejected"),
        )))
        self.cog.bot.fetch_channel = AsyncMock(return_value=channel)
        use = SimpleNamespace(id="override")

        async def insert(match, item):
            match.token_challenge_use = item.id
            await match.insert()

        with (
            patch("elo_bot.extensions.challenge.owned_challenge_code", new=AsyncMock(return_value=use)),
            patch("elo_bot.extensions.challenge.insert_challenge", new=insert),
            patch("elo_bot.extensions.challenge.delete_unreserved_match", new=AsyncMock(return_value=True)) as refund,
        ):
            await self.cog.challenge_send.callback.func(self.cog, self.ctx, self.opponent, *DISTRICTS,
                                                        override_code="private")
        self.assertTrue(channel.send.await_args.args[0].startswith(self.opponent.mention))
        self.assertEqual(refund.await_args.args[0].token, self.persisted[0].token)
        self.assertIn("Challenge Override returned", self.ctx.send.await_args.args[0])

    async def test_created_challenge_retains_timing_through_acceptance(self) -> None:
        await self.send()
        match = self.persisted[0]
        matched_time = match.matched_time
        match.participants[1].districts = DISTRICTS
        self.ctx.author = self.opponent
        self.ctx.channel = None
        self.ctx.custom_id = f"challenge_accept|{match.token}"
        self.ctx.message.edit = AsyncMock()
        self.matches.return_value = match
        self.players.side_effect = lambda query, **_kwargs: (
            self.sender if query == {"user_id": "111"} else self.recipient
        )
        accepted_at = NOW.timestamp() + 120
        self.enterContext(patch("elo_bot.extensions.challenge.datetime")).now.side_effect = [
            datetime.fromtimestamp(accepted_at, tz=timezone.utc),
        ]
        saved = []

        async def save_match(value):
            saved.append(value.model_copy(deep=True))
            return value

        with (patch.object(Match, "save_changes", new=save_match),
              patch.object(Player, "save_changes", new=AsyncMock(return_value=self.sender)),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42"))):
            await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

        self.assertEqual(len(saved), 1)
        committed = saved[0]
        self.assertTrue(committed.confirmation_tracking)
        self.assertEqual(committed.matched_time, matched_time)
        self.assertEqual((committed.participants[0].confirmed_at, committed.participants[0].confirmation_method),
                         (matched_time, "ready"))
        self.assertEqual((committed.participants[1].confirmed_at, committed.participants[1].confirmation_method),
                         (accepted_at, "manual"))

        fixture = ResultRetryState(self)
        fixture.setUp()
        result_match = fixture.match.copy()
        captured = committed.model_dump(by_alias=True)
        for field in ("_id", "thread", "final_districts", "hosts", "times", "msg"):
            captured[field] = result_match[field]
        for participant, result_participant in zip(captured["participants"], result_match["participants"]):
            participant["result"] = result_participant["result"]
            participant["bases"] = result_participant["bases"]
        fixture.match.clear()
        fixture.match.update(captured)

        async def transaction_without_wallet(action):
            return await action(None)

        with (patch("elo_bot.features.results.operations.transaction", new=transaction_without_wallet),
              patch("elo_bot.features.results.operations.apply_ranked_awards", new_callable=AsyncMock)):
            self.assertTrue(await fixture.cog._finalize_match_results_locked(match.token, RESULTS))
        recorded = fixture.state.records["11"]
        self.assertTrue(recorded.is_challenge)
        self.assertEqual(recorded.matched_time, matched_time)
        self.assertEqual((recorded.players["111"].confirmed_at, recorded.players["111"].confirmation_method),
                         (matched_time, "ready"))
        self.assertEqual((recorded.players["222"].confirmed_at, recorded.players["222"].confirmation_method),
                         (accepted_at, "manual"))
        window = SeasonWindow("current", None, 32536799999)
        accumulator = StatsAccumulator()
        accumulator.add(RecordedStatsRow.model_validate(recorded.model_dump(by_alias=True)), window)
        stats = accumulator.finish(window)
        self.assertEqual((stats.confirmation_average, stats.confirmation_samples), (60, 2))
        self.assertEqual((stats.non_instant_average, stats.non_instant_samples), (120, 1))

    async def test_cutoff_challenges_do_not_create_debt_against_new_normals(self) -> None:
        # Given: mm | cc mm cc m, stored out of order, for both participants.
        history = [self.record(i + 1, age=100 - i, challenge=kind == "c")
                   for i, kind in enumerate("ccmmccm")]
        history += [self.record(20 + i, age=WEEK + 100 - i) for i in range(2)]
        self.sender.matches = list(reversed(history))
        self.recipient.matches = list(reversed(history))
        # When: the latest normal match supplies one available challenge.
        await self.send()
        # Then: the real callback persists and publishes the invitation.
        self.assert_sent()

    def test_game_forfeit_does_not_grant_challenge_credit(self) -> None:
        record = self.record(1, age=2)
        record.bcc_forfeit = True
        self.assertEqual(weekly_challenge_balance([record], NOW.timestamp()), 0)

    def test_weekly_balance_replays_order_and_never_uses_expired_or_future_normals(self) -> None:
        for sequence, expected in (("", 0), ("ccmmcc", 0), ("ccmmccm", 1), ("mmmcc", 1), ("ccm", 1)):
            with self.subTest(sequence=sequence):
                # Given: recent history has equal timestamps, with IDs defining match order.
                history = [self.record(i + 1, challenge=kind == "c") for i, kind in enumerate(sequence)]
                history += [self.record(100, age=WEEK + 1), self.record(101, age=-1)]
                # When: the balance is reconstructed from an unordered history.
                balance = weekly_challenge_balance(list(reversed(history)), NOW.timestamp())
                # Then: only seven-day normal matches can supply unused allowance.
                self.assertEqual(balance, expected)

    async def test_accepted_unrecorded_challenge_consumes_allowance_without_double_counting(self) -> None:
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                # Given: an accepted challenge is either awaiting results or already in player history.
                active = Match.model_construct(token="ACTIVE", matched_time=NOW.timestamp(), is_challenge=True,
                                               participants=[
                                                   Participant(user_id="111", confirmed=True),
                                                   Participant(user_id="222", confirmed=True),
                                               ], recorded_match_id="3" if recorded else None)
                self.sender.matches = [self.record(1), self.record(2)]
                if recorded:
                    self.sender.matches.append(self.record(3, challenge=True))
                with patch.object(Match, "find", return_value=MagicMock(to_list=AsyncMock(return_value=[active]))):
                    # When: the same logical challenge is accounted for.
                    balance = await available_challenges(self.sender, NOW.timestamp())
                # Then: it consumes exactly one normal match, not zero or two.
                self.assertEqual(balance, 1)

    async def test_old_or_future_normal_matches_cannot_supply_eligibility(self) -> None:
        for age in (WEEK + 1, -1):
            with self.subTest(age=age):
                # Given: the sender's only normal match is outside the rolling week.
                self.sender.matches = [self.record(1, age=age)]
                self.players.side_effect = [self.sender, self.recipient]
                self.ctx.send.reset_mock()
                # When: the sender requests a challenge.
                await self.send()
                # Then: that record cannot authorize an invitation.
                self.assertEqual(self.persisted, [])
                self.ctx.send.assert_awaited_once()
                self.assertIn("Available challenges: `0`", self.ctx.send.await_args.args[0])

    async def test_week_boundary_and_current_time_normal_matches_are_included(self) -> None:
        for age in (WEEK, 0):
            with self.subTest(age=age):
                # Given: the sender's normal match lies exactly on a window boundary.
                self.sender.matches = [self.record(1, age=age)]
                self.players.side_effect = [self.sender, self.recipient]
                self.persisted.clear()
                self.opponent.send.reset_mock()
                self.ctx.send.reset_mock()
                # When: the sender requests a challenge.
                await self.send()
                # Then: either boundary counts as recent normal activity.
                self.assert_sent()

    async def test_old_challenges_do_not_reduce_recent_eligibility(self) -> None:
        # Given: a recent normal match followed in the list by an expired challenge.
        self.sender.matches = [self.record(1), self.record(2, age=WEEK + 1, challenge=True)]
        # When: the sender requests a challenge.
        await self.send()
        # Then: only the normal match within the rolling week contributes.
        self.assert_sent()

    async def test_sender_weekly_cap_applies_even_with_an_override(self) -> None:
        # Given: the eligible sender has already used both weekly acceptance slots.
        week = f"{NOW.year}.{NOW.strftime('%U')}"
        self.sender.last_challenged = [week, week]
        self.override.return_value = True
        # When: the sender requests another challenge with a valid override.
        await self.send()
        # Then: the sender's independent weekly cap still prevents a persisted invitation.
        self.ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You may only challenge twice per week.", ephemeral=True)
        self.assertEqual(self.persisted, [])
        self.opponent.send.assert_not_awaited()

    async def test_recipient_sending_allowance_does_not_limit_received_challenges(self) -> None:
        # Given: the eligible recipient has already sent two accepted challenges this week.
        week = f"{NOW.year}.{NOW.strftime('%U')}"
        self.recipient.last_challenged = [week, week]
        # When: someone else challenges them.
        await self.send()
        # Then: their sending allowance does not block the incoming invitation.
        self.assert_sent()

    async def test_override_preserves_existing_activity_bypass(self) -> None:
        # Given: a valid override but neither participant has recent matches.
        self.sender.matches = []
        self.recipient.matches = []
        self.override.return_value = True
        # When: the sender requests a challenge.
        await self.send()
        # Then: the existing activity override still authorizes the committed invitation.
        self.assert_sent()
        self.assertTrue(self.persisted[0].challenge_activity_override)

    async def test_recent_same_opponent_restriction_remains(self) -> None:
        # Given: enough normal activity but the sender's recent challenge was against this opponent.
        recent_challenge = self.record(2, challenge=True)
        recent_challenge.players["111"].opponent = "222"
        self.sender.matches = [self.record(1), recent_challenge, self.record(3)]
        # When: the sender requests another challenge against that same player.
        await self.send()
        # Then: the separate repeat-opponent rule still rejects the request before storage.
        self.ctx.send.assert_awaited_once_with(
            f"{ERROR_EMOJI} You challenged <@222> recently. Buy Challenge Override in `/tokens shop`.", ephemeral=True,
        )
        self.assertEqual(self.persisted, [])
        self.opponent.send.assert_not_awaited()

    async def test_acceptance_consumes_only_sender_allowance(self) -> None:
        # Given: a pending invitation with an eligible recipient accepting it.
        self.ctx.author = self.opponent
        self.ctx.channel = None
        self.ctx.custom_id = "challenge_accept|TOKEN"
        self.ctx.message.edit = AsyncMock()
        match = Match.model_construct(token="TOKEN", matched_time=NOW.timestamp(), participants=[
            Participant(user_id="111", districts=DISTRICTS, confirmed=True),
            Participant(user_id="222", districts=DISTRICTS),
        ])
        self.matches.return_value = match
        self.players.side_effect = None
        self.players.side_effect = [self.sender, self.recipient, self.sender]
        saved: list[tuple[str, list[str]]] = []

        async def save_player(player: Player) -> Player:
            saved.append((player.user_id, list(player.last_challenged)))
            return player

        # When: the actual acceptance callback persists the sender's allowance.
        with (patch.object(Match, "save_changes", new=AsyncMock(return_value=match)),
              patch.object(Player, "save_changes", new=save_player),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42"))):
            callback = self.cog.challenge_accept_button.callback
            await getattr(callback, "func", callback)(self.cog, self.ctx)
        # Then: only the sender has one consumed slot in storage.
        self.assertEqual(saved, [("111", [f"{NOW.year}.{NOW.strftime('%U')}", ""])])
        self.assertEqual(self.recipient.last_challenged, ["", ""])

    def pending_acceptance(self, override: bool = False) -> Match:
        self.ctx.author = self.opponent
        self.ctx.channel = None
        self.ctx.custom_id = "challenge_accept|TOKEN"
        self.ctx.message.edit = AsyncMock()
        match = Match.model_construct(token="TOKEN", matched_time=NOW.timestamp(), is_challenge=True,
                                      challenge_activity_override=override, participants=[
                                          Participant(user_id="111", districts=DISTRICTS, confirmed=True),
                                          Participant(user_id="222", districts=DISTRICTS),
                                      ])
        self.matches.return_value = match
        self.players.side_effect = lambda query, **_kwargs: (
            self.sender if query == {"user_id": "111"} else self.recipient
        )
        return match

    async def test_acceptance_at_the_24_hour_deadline_is_refused(self) -> None:
        match = self.pending_acceptance()
        match.matched_time = NOW.timestamp() - 24 * 60 * 60

        await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

        self.ctx.send.assert_awaited_once()
        self.assertEqual(self.ctx.send.await_args.args[0], f"{ERROR_EMOJI} This challenge has expired.")
        self.accept.assert_not_awaited()

    async def test_acceptance_names_a_deregistered_challenger(self) -> None:
        self.pending_acceptance()
        self.players.side_effect = lambda query, **_kwargs: None if query == {"user_id": "111"} else self.recipient

        await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

        self.ctx.send.assert_awaited_once()
        self.assertEqual(self.ctx.send.await_args.args[0], f"{ERROR_EMOJI} The challenger is no longer registered.")
        self.accept.assert_not_awaited()

    async def test_district_choice_waiting_on_acceptance_cannot_change_accepted_districts(self) -> None:
        match = self.pending_acceptance()
        lock = asyncio.Lock()
        ctx = MagicMock(author=self.opponent, channel=None, custom_id="district_select|TOKEN|0",
                        values=["Skeleton Park"], defer=AsyncMock(), send=AsyncMock())
        cog = match_module.MatchCommands(MagicMock())
        callback = cog.district_select.callback
        with patch_sites(("elo_bot.extensions.match.lifecycle.CHALLENGE_ACCEPT_LOCK",
                          "elo_bot.extensions.challenge.CHALLENGE_ACCEPT_LOCK"), lock, create=True), \
                patch.object(Match, "save_changes", new_callable=AsyncMock) as save:
            async with lock:
                select = asyncio.create_task(getattr(callback, "func", callback)(cog, ctx))
                for _ in range(5):
                    await asyncio.sleep(0)
                ctx.send.assert_not_awaited()
                # Acceptance commits while the district choice waits for the lock.
                match.participants[1].confirmed = True
            await wait_for(select, timeout=1)

        ctx.send.assert_awaited_once()
        self.assertEqual(ctx.send.await_args.args[0],
                         f"{ERROR_EMOJI} The challenge is already accepted, so its districts are fixed.")
        self.assertEqual(match.participants[1].districts, DISTRICTS)
        save.assert_not_awaited()

    def accepted_threadless(self) -> Match:
        match = self.pending_acceptance()
        match.participants[1].confirmed = True
        match.base_submission = True
        match.is_war = True
        match.times = [None, None]
        match.final_districts = [None, None, None]
        return match

    async def click_submit_bases(self, write: AsyncMock) -> None:
        self.ctx.custom_id = "submit_bases|TOKEN"
        self.ctx.send_modal = AsyncMock()
        cog = match_module.MatchCommands(MagicMock())
        # update_one serves the pre-fix check of code that wrote the request without reading it back.
        collection = MagicMock(find_one_and_update=write,
                               update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))
        with patch.object(Match, "get_pymongo_collection", return_value=collection), \
                patch.object(Match, "save_changes", new_callable=AsyncMock):
            await cog.submit_bases_button.callback.func(cog, self.ctx)

    async def test_submit_bases_while_the_accepted_thread_opens_records_the_request(self) -> None:
        match = self.accepted_threadless()
        write = AsyncMock(return_value={"participants": [{"confirmed": True}, {"confirmed": True}]})

        await self.click_submit_bases(write)

        # The request only counts while no thread is bound; confirm_match keeps it when binding.
        write.assert_awaited_once_with({"_id": match.id, "thread": None},
                                       {"$set": {"participants.1.submit_bases": True}},
                                       return_document=ReturnDocument.AFTER)
        self.ctx.send.assert_awaited_once_with(
            f"{IMPORTANT_EMOJI} The match thread is being opened. "
            f"We will let the helpers know that you wish to submit bases!", ephemeral=True)

    async def test_submit_bases_replies_from_the_stored_match_not_the_earlier_read(self) -> None:
        match = self.pending_acceptance()
        match.base_submission, match.is_war, match.times = True, True, [None, None]
        match.final_districts = [None, None, None]

        # Only the sender has Submit Bases before acceptance. The click read an unaccepted invitation, and
        # acceptance committed before the request was written.
        self.ctx.author = MagicMock(id=111)
        stored = {"_id": match.id, "thread": None, "participants": [{"confirmed": True}, {"confirmed": True}]}
        flags_at_reply = []

        async def write(query, update, **_kwargs):
            self.assertEqual(query, {"_id": match.id, "thread": None})
            for path, value in update["$set"].items():
                _, index, field = path.split(".")
                stored["participants"][int(index)][field] = value
            return stored

        self.ctx.send.side_effect = lambda *_args, **_kwargs: flags_at_reply.append(
            [participant.get("submit_bases") for participant in stored["participants"]])

        await self.click_submit_bases(AsyncMock(side_effect=write))

        self.ctx.send.assert_awaited_once_with(
            f"{IMPORTANT_EMOJI} The match thread is being opened. "
            f"We will let the helpers know that you wish to submit bases!", ephemeral=True)
        self.assertEqual(flags_at_reply, [[True, None]])

    async def test_submit_bases_promises_nothing_when_the_request_cannot_be_saved(self) -> None:
        self.accepted_threadless()
        with self.assertRaises(OperationFailure):
            await self.click_submit_bases(AsyncMock(side_effect=OperationFailure("write failed")))

        self.ctx.send.assert_not_awaited()

    async def test_submit_bases_from_someone_outside_the_match_is_refused(self) -> None:
        self.accepted_threadless()
        self.ctx.author = MagicMock(id=333)
        write = AsyncMock(return_value={"participants": [{"confirmed": True}, {"confirmed": True}]})

        await self.click_submit_bases(write)

        write.assert_not_awaited()
        self.ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                                               ephemeral=True)

    async def test_an_unconfirmed_invitation_edit_is_logged_and_the_thread_receipt_still_sent(self) -> None:
        self.pending_acceptance()
        self.ctx.message = MagicMock(_channel_id=1234, embeds=[ipy.Embed(title="**YOU HAVE BEEN CHALLENGED!**")],
                                     edit=AsyncMock(return_value=None))
        with (patch.object(Match, "save_changes", new_callable=AsyncMock),
              patch.object(Player, "save_changes", new_callable=AsyncMock),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")),
              self.assertLogs(level="ERROR") as logs):
            await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

        self.assertIn("invitation could not be updated", logs.output[0])
        self.assertIn("<#42>", self.ctx.send.await_args.args[0])

    async def test_submit_bases_after_the_thread_opened_uses_the_regular_submission(self) -> None:
        match = self.accepted_threadless()
        opened = match.model_copy(deep=True)
        opened.thread, opened.final_districts = "42", list(DISTRICTS)
        opened.participants[1].bases = [None, None, None]
        self.matches.side_effect = [match, opened]

        await self.click_submit_bases(AsyncMock(return_value=None))

        self.ctx.send.assert_not_awaited()
        self.ctx.send_modal.assert_awaited_once()

    async def test_acceptance_waits_for_a_district_choice_being_saved(self) -> None:
        match = self.pending_acceptance()
        match.participants[1].districts = [*DISTRICTS[:2], None]
        edit = self.enterContext(patch("elo_bot.extensions.challenge.edit_channel_message", new_callable=AsyncMock))
        lock = asyncio.Lock()
        # create=True (first target only) lets the pre-fix check patch code without a shared district lock.
        with patch_sites(("elo_bot.extensions.match.lifecycle.CHALLENGE_ACCEPT_LOCK",
                          "elo_bot.extensions.challenge.CHALLENGE_ACCEPT_LOCK"), lock, create=True), \
                patch.object(Match, "save_changes", new_callable=AsyncMock), \
                patch.object(Player, "save_changes", new_callable=AsyncMock), \
                patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")):
            async with lock:
                accept = asyncio.create_task(self.cog.challenge_accept_button.callback.func(self.cog, self.ctx))
                for _ in range(5):
                    await asyncio.sleep(0)
                self.ctx.send.assert_not_awaited()
                # The third district choice commits while acceptance waits for the lock.
                match.participants[1].districts[2] = DISTRICTS[2]
            await wait_for(accept, timeout=1)

        self.accept.assert_awaited_once()
        self.assertIn("<#42>", edit.await_args.kwargs["content"])
        self.ctx.send.assert_not_awaited()

    async def test_a_ranked_pairing_made_while_the_send_waits_blocks_the_challenge(self) -> None:
        self.sender.matches = self.recipient.matches = [self.record(index) for index in range(1, 4)]
        paired = Match.model_construct(id=PydanticObjectId(), thread=None,
                                       participants=[Participant(user_id="111"), Participant(user_id="222")])
        pair_reads = []

        def find(query, *_args, **_kwargs):
            if "$all" in str(query.get("participants", "")):
                pair_reads.append(query)
                # The second read happens inside the queue lock, after a ranked pairing committed.
                return MagicMock(to_list=AsyncMock(return_value=[] if len(pair_reads) == 1 else [paired]))
            return MagicMock(to_list=AsyncMock(return_value=[]))

        Match.find.side_effect = find
        self.cog.bot.fetch_channel = AsyncMock(return_value=None)

        await self.send()

        self.ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You already have a pending match against <@222>.",
                                               ephemeral=True)
        self.assertEqual(self.persisted, [])

    async def test_accepted_challenge_waiting_for_its_thread_is_shown_as_accepted(self) -> None:
        match = self.accepted_threadless()
        with patch.object(occupancy_module, "Match",
                          new=MagicMock(find=MagicMock(return_value=MagicMock(to_list=AsyncMock(return_value=[match]))))):
            for player_id, opponent_id in (("111", "222"), ("222", "111")):
                with self.subTest(player=player_id):
                    occupied = await occupancy_module.is_player_occupied(player_id, challenge=True)
                    self.assertEqual(occupied.message, f"Your challenge against <@{opponent_id}> is accepted. "
                                                       f"Its match thread is being opened.")

    async def test_acceptance_rechecks_both_players_before_any_write(self) -> None:
        for sender in (True, False):
            with self.subTest(sender=sender):
                # Given: a participant's only normal has expired since the invitation was sent.
                match = self.pending_acceptance()
                self.sender.matches = [self.record(1)]
                self.recipient.matches = [self.record(1)]
                (self.sender if sender else self.recipient).matches = [self.record(1, age=WEEK + 1)]
                self.ctx.send.reset_mock()
                with (patch.object(Match, "save_changes", new_callable=AsyncMock) as save,
                      patch.object(Player, "save_changes", new_callable=AsyncMock) as save_player,
                      patch("elo_bot.extensions.challenge.confirm_match", new_callable=AsyncMock) as confirm):
                    # When: the recipient accepts.
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
                # Then: neither storage, confirmation, nor success controls are changed.
                save.assert_not_awaited()
                save_player.assert_not_awaited()
                confirm.assert_not_awaited()
                self.assertFalse(match.participants[1].confirmed)
                self.ctx.message.edit.assert_not_awaited()
                self.ctx.send.assert_awaited_once()

    async def test_acceptance_preserves_consumed_override(self) -> None:
        # Given: the stored invitation used an override, and neither player has recent activity.
        match = self.pending_acceptance(override=True)
        self.sender.matches = []
        self.recipient.matches = []
        with (patch.object(Match, "save_changes", new=AsyncMock(return_value=match)),
              patch.object(Player, "save_changes", new=AsyncMock(return_value=self.sender)),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")) as confirm):
            # When: the invitation is accepted without reusing the consumed code.
            await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
        # Then: the persisted override authorizes acceptance and consumes the sender's weekly slot.
        self.assertTrue(match.participants[1].confirmed)
        self.assertEqual(self.sender.last_challenged, [f"{NOW.year}.{NOW.strftime('%U')}", ""])
        confirm.assert_awaited_once()

    async def test_acceptance_rechecks_weekly_cap_even_with_override(self) -> None:
        # Given: another invitation consumed the sender's last weekly slot.
        match = self.pending_acceptance(override=True)
        self.sender.last_challenged = [f"{NOW.year}.{NOW.strftime('%U')}"] * 2
        with (patch.object(Match, "save_changes", new_callable=AsyncMock) as save,
              patch("elo_bot.extensions.challenge.confirm_match", new_callable=AsyncMock) as confirm):
            # When: the recipient accepts this older invitation.
            await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
        # Then: an override cannot bypass the weekly cap or commit acceptance.
        save.assert_not_awaited()
        confirm.assert_not_awaited()
        self.assertFalse(match.participants[1].confirmed)

    async def test_concurrent_acceptances_cannot_reuse_the_same_allowance(self) -> None:
        # Given: two invitations share participants with one normal match apiece.
        first = self.pending_acceptance()
        second = first.model_copy(deep=True)
        second.token = "SECOND"
        second_started = Event()
        second_ctx = MagicMock(author=self.opponent, channel=None, custom_id="challenge_accept|SECOND",
                               defer=AsyncMock(side_effect=lambda **_kwargs: second_started.set()),
                               send=AsyncMock(), message=MagicMock(edit=AsyncMock()))
        accepted = []
        saved_players = []

        async def find_match(query) -> Match:
            return second if query == {"token": "SECOND"} else first

        async def save_match(match: Match) -> Match:
            # The second acceptance has started and now waits for the lock this commit holds.
            await wait_for(second_started.wait(), timeout=1)
            accepted.append(match.model_copy(deep=True))
            return match

        async def save_player(player: Player) -> Player:
            saved_players.append(player.user_id)
            return player

        with (patch.object(Match, "find_one", new=AsyncMock(side_effect=find_match)),
              patch.object(Match, "save_changes", new=save_match),
              patch.object(Player, "save_changes", new=save_player),
              patch.object(Match, "find", return_value=MagicMock(to_list=AsyncMock(side_effect=lambda: accepted))),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")) as confirm):
            # When: both acceptances overlap before the first challenge has results.
            await wait_for(gather(
                self.cog.challenge_accept_button.callback.func(self.cog, self.ctx),
                self.cog.challenge_accept_button.callback.func(self.cog, second_ctx),
            ), timeout=2)
        # Then: only the first acceptance commits, consumes a weekly slot, and opens a thread.
        self.assertTrue(first.participants[1].confirmed)
        self.assertFalse(second.participants[1].confirmed)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(saved_players, ["111"])
        confirm.assert_awaited_once()

    async def test_acceptance_failure_never_announces_success(self) -> None:
        # Given: committing acceptance fails.
        self.pending_acceptance()
        save = AsyncMock(side_effect=OperationFailure("write failed"))
        with (patch.object(Match, "save_changes", new=save),
              patch.object(Player, "save_changes", new_callable=AsyncMock) as save_player,
              patch("elo_bot.extensions.challenge.confirm_match", new_callable=AsyncMock) as confirm):
            # When: the real acceptance callback reaches the failing boundary.
            with self.assertRaises(OperationFailure):
                await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
        # Then: nothing is published or charged.
        self.ctx.send.assert_not_awaited()
        confirm.assert_not_awaited()
        save_player.assert_not_awaited()
        self.ctx.message.edit.assert_not_awaited()

    def accepted_invitation(self, *, base_submission: bool = True) -> MagicMock:
        match = self.pending_acceptance()
        match.base_submission = base_submission
        self.ctx.message.embeds = [ipy.Embed(title="**YOU HAVE BEEN CHALLENGED!**",
                                             description="The challenge expires in 24 hours.")]
        return self.enterContext(patch("elo_bot.extensions.challenge.edit_channel_message", new_callable=AsyncMock))

    async def test_thread_failure_after_acceptance_says_the_thread_will_be_retried(self) -> None:
        # TypeError is what interactions.py raises after exhausting its retries of a server error.
        for failure in (ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")), TimeoutError(),
                        TypeError("'NoneType' object is not subscriptable")):
            with self.subTest(failure=type(failure).__name__):
                edit = self.accepted_invitation()
                self.sender.last_challenged = ["", ""]
                self.accept.reset_mock()
                self.ctx.send.reset_mock()
                with (patch.object(Match, "save_changes", new_callable=AsyncMock),
                      patch.object(Player, "save_changes", new_callable=AsyncMock),
                      patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(side_effect=failure)),
                      self.assertLogs(level="ERROR")):
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

                self.accept.assert_awaited_once()
                # The invitation itself says the thread is pending; no separate reply is sent.
                self.assertEqual(edit.await_args.kwargs["content"],
                                 f"{IMPORTANT_EMOJI} The challenge is accepted. Its thread publication is incomplete "
                                 f"and will be retried.")
                self.ctx.send.assert_not_awaited()

    async def test_failed_invitation_update_after_a_created_thread_still_confirms(self) -> None:
        for failure in (ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")), TimeoutError()):
            with self.subTest(failure=type(failure).__name__):
                edit = self.accepted_invitation()
                edit.side_effect = failure
                with (patch.object(Match, "save_changes", new_callable=AsyncMock),
                      patch.object(Player, "save_changes", new_callable=AsyncMock),
                      patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")),
                      self.assertLogs(level="ERROR")):
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

                self.assertIn("<#42>", self.ctx.send.await_args.args[0])
                self.assertTrue(self.ctx.send.await_args.args[0].startswith(str(SUCCESS_EMOJI)))

    async def test_accepted_invitation_shows_its_state_and_offers_bases_only_when_enabled(self) -> None:
        for base_submission in (True, False):
            with self.subTest(base_submission=base_submission):
                edit = self.accepted_invitation(base_submission=base_submission)
                with (patch.object(Match, "save_changes", new_callable=AsyncMock),
                      patch.object(Player, "save_changes", new_callable=AsyncMock),
                      patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42"))):
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)

                payload = edit.await_args.kwargs
                self.assertIn("embeds", payload)
                embed = payload["embeds"][0]
                self.assertEqual(embed["title"], "**Challenge Accepted**")
                self.assertEqual(embed["description"], SUBMIT_BASES_HINT if base_submission else "")
                self.assertEqual([component.label for component in payload["components"]],
                                 ["Submit Bases"] if base_submission else [])
                # The thread link is on the invitation rather than in a separate reply.
                self.assertIn("<#42>", payload["content"])
                self.ctx.send.assert_not_awaited()

    async def test_duplicate_acceptance_does_not_consume_another_weekly_slot(self) -> None:
        # Given: the invitation has already been accepted.
        match = self.pending_acceptance()
        match.participants[1].confirmed = True
        with (patch.object(Match, "save_changes", new_callable=AsyncMock) as save,
              patch.object(Player, "save_changes", new_callable=AsyncMock) as save_player,
              patch("elo_bot.extensions.challenge.confirm_match", new_callable=AsyncMock) as confirm):
            # When: a stale acceptance button is clicked.
            await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
        # Then: neither acceptance, quota, nor thread creation runs again.
        save.assert_not_awaited()
        save_player.assert_not_awaited()
        confirm.assert_not_awaited()

    async def test_acceptance_tracks_only_new_challenges_and_preserves_first_time(self) -> None:
        for tracking in (False, True):
            with self.subTest(tracking=tracking):
                match = self.pending_acceptance()
                match.confirmation_tracking = tracking
                self.sender.last_challenged = ["", ""]
                stored = []

                async def save_match(value):
                    stored.append(value.model_copy(deep=True))
                    return value

                with (patch.object(Match, "save_changes", new=save_match),
                      patch.object(Player, "save_changes", new=AsyncMock(return_value=self.sender)),
                      patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")) as confirm):
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
                    await self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
                self.assertEqual(len(stored), 1)
                self.assertTrue(stored[0].participants[1].confirmed)
                self.assertEqual(stored[0].participants[1].confirmed_at, NOW.timestamp() if tracking else None)
                self.assertEqual(stored[0].participants[1].confirmation_method, "manual" if tracking else None)
                self.assertEqual(match.participants[1].confirmed_at, NOW.timestamp() if tracking else None)
                confirm.assert_awaited_once()

    async def test_concurrent_duplicate_acceptance_keeps_first_timestamp(self) -> None:
        match = self.pending_acceptance(override=True)
        match.confirmation_tracking = True
        second_started = Event()
        saved = []

        async def find_match(_query):
            return match

        async def save_match(value):
            # The duplicate acceptance has started and now waits for the lock this commit holds.
            await wait_for(second_started.wait(), timeout=2)
            saved.append(value.model_copy(deep=True))
            return value

        second_ctx = MagicMock(author=self.opponent, channel=None, custom_id="challenge_accept|TOKEN",
                               defer=AsyncMock(side_effect=lambda **_kwargs: second_started.set()),
                               send=AsyncMock(), message=MagicMock(edit=AsyncMock()))
        with (patch.object(Match, "find_one", new=AsyncMock(side_effect=find_match)),
              patch.object(Match, "save_changes", new=save_match),
              patch.object(Player, "save_changes", new=AsyncMock(return_value=self.sender)),
              patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")) as confirm):
            await wait_for(gather(
                self.cog.challenge_accept_button.callback.func(self.cog, self.ctx),
                self.cog.challenge_accept_button.callback.func(self.cog, second_ctx),
            ), timeout=3)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].participants[1].confirmed_at, NOW.timestamp())
        self.assertEqual(saved[0].participants[1].confirmation_method, "manual")
        confirm.assert_awaited_once()

    async def test_acceptance_serializes_with_cancellation_and_rejection(self) -> None:
        for action in ("cancel", "reject"):
            for accept_first in (True, False):
                with self.subTest(action=action, accept_first=accept_first):
                    match = self.pending_acceptance(override=True)
                    match.confirmation_tracking = True
                    self.sender.last_challenged = ["", ""]
                    snapshot = match.model_copy(deep=True)
                    stored = [match]
                    entered = Event()
                    release = Event()
                    other_ready = Event()
                    # Reject belongs to the recipient and Cancel to the sender.
                    actor = self.opponent if action == "reject" else MagicMock(id=111, mention="<@111>")
                    terminal = MagicMock(author=actor, channel=None,
                                         custom_id=f"challenge_{action}|TOKEN",
                                         defer=AsyncMock(), send=AsyncMock(return_value=MagicMock(id=12)),
                                         message=MagicMock(edit=AsyncMock(), components=[]),
                                         edit=AsyncMock(), edit_origin=AsyncMock())
                    prompt_context(terminal, self.cog.bot)
                    response = MagicMock(custom_id=PROMPT_CONFIRM, payload_role_ids=frozenset(), defer=AsyncMock(), edit_origin=AsyncMock())
                    self.cog.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=response))
                    self.cog.bot.fetch_user = AsyncMock(return_value=MagicMock(id=111, send=AsyncMock()))

                    async def find_match(_query):
                        return stored[0]

                    async def save_match(value):
                        if accept_first:
                            entered.set()
                            await wait_for(release.wait(), timeout=2)
                        return value

                    async def delete_match(_match, *, pre_thread, missing_ok=True):
                        if not accept_first:
                            entered.set()
                            await wait_for(release.wait(), timeout=2)
                        if stored[0] is None or stored[0].participants[1].confirmed:
                            return False
                        stored[0] = None
                        return True

                    async def wait_component(**_kwargs):
                        other_ready.set()
                        return MagicMock(ctx=response)

                    if accept_first:
                        self.cog.bot.wait_for_component.side_effect = wait_component
                    else:
                        # Acceptance has started once it defers; it then waits for the lock the close holds.
                        self.ctx.defer = AsyncMock(side_effect=lambda **_kwargs: other_ready.set())
                    with (patch.object(Match, "find_one", new=AsyncMock(side_effect=find_match)),
                          patch.object(Match, "save_changes", new=save_match),
                          patch.object(Player, "save_changes", new=AsyncMock(return_value=self.sender)),
                          patch("elo_bot.extensions.challenge.delete_unreserved_match", new=delete_match),
                          patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")) as confirm):
                        accept = lambda: self.cog.challenge_accept_button.callback.func(self.cog, self.ctx)
                        terminal_callback = getattr(self.cog, f"challenge_{action}_button").callback.func
                        if accept_first:
                            first = asyncio.create_task(accept())
                            await wait_for(entered.wait(), timeout=2)
                            # Terminal callback holds a stale pre-acceptance snapshot.
                            with patch.object(Match, "find_one", new=AsyncMock(return_value=snapshot)):
                                second = asyncio.create_task(terminal_callback(self.cog, terminal))
                                await wait_for(other_ready.wait(), timeout=2)
                                release.set()
                                await wait_for(gather(first, second), timeout=2)
                        else:
                            first = asyncio.create_task(terminal_callback(self.cog, terminal))
                            await wait_for(entered.wait(), timeout=2)
                            second = asyncio.create_task(accept())
                            await wait_for(other_ready.wait(), timeout=2)
                            release.set()
                            await wait_for(gather(first, second), timeout=2)
                    if accept_first:
                        self.assertIsNotNone(stored[0])
                        self.assertEqual(stored[0].participants[1].confirmed_at, NOW.timestamp())
                        confirm.assert_awaited_once()
                        self.assertIn("It was not", response.edit_origin.await_args.kwargs["content"])
                    else:
                        self.assertIsNone(stored[0])
                        confirm.assert_not_awaited()
                        self.assertFalse(match.participants[1].confirmed)

    async def test_failed_challenge_persistence_does_not_publish_success(self) -> None:
        # Given: both players qualify but inserting the invitation fails.
        with patch.object(Match, "insert", new=AsyncMock(side_effect=OperationFailure("write failed"))):
            # When: the send callback encounters the database failure.
            with self.assertRaises(OperationFailure):
                await self.send()
        # Then: neither an invitation nor a success acknowledgement is published.
        self.assertEqual(self.persisted, [])
        self.opponent.send.assert_not_awaited()
        self.ctx.send.assert_not_awaited()

    async def test_failed_invitation_delivery_preserves_committed_match_without_success(self) -> None:
        # Given: the invitation commits but delivering it to the recipient fails.
        self.opponent.send.side_effect = RuntimeError("delivery failed")
        # When: the sender requests a challenge.
        with self.assertRaisesRegex(RuntimeError, "delivery failed"):
            await self.send()
        # Then: the committed match remains and the sender gets no false success acknowledgement.
        self.assertEqual(len(self.persisted), 1)
        self.ctx.send.assert_not_awaited()
