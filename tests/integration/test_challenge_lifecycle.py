import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.core.finals import FinalError
from elo_bot.core.token_items import TokenItem
from elo_bot.db import Match, Participant, Player
from elo_bot.db.token_models import TokenItemUse
from elo_bot.extensions.challenge import ChallengeCommands
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.matches.occupancy import is_player_occupied, unfinished_opponents
from elo_bot.features.matches.challenges import accept_challenge, challenge_week
from elo_bot.features.matches.cleanup import delete_unreserved_match
from elo_bot.features.tokens.challenge_items import insert_challenge, owned_challenge_code
from elo_bot.features.tokens.items import activate, purchase
from elo_bot.features.tokens.wallets import ensure_wallet
from tests._contexts import private_reply, private_reply_context
from tests.integration._final_fixture import FinalScenarioCase

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
WEEK = challenge_week(NOW)
DISTRICTS = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]


class ChallengeCase(FinalScenarioCase):
    async def challenge(self, token: str = "challenge", *, sender: str = "1", recipient: str = "2",
                        tracking: bool = True, code: TokenItemUse | None = None, accepted: bool = False,
                        matched_time: float = NOW.timestamp(), override: bool = False) -> Match:
        match = Match(token=token, matched_time=matched_time, is_challenge=True, confirmation_tracking=tracking,
                      challenge_activity_override=override, participants=[
                          Participant(user_id=sender, districts=DISTRICTS, confirmed=True, confirmed_at=100.0,
                                      confirmation_method="ready"),
                          Participant(user_id=recipient, districts=DISTRICTS, confirmed=accepted),
                      ])
        if code is None:
            await match.insert()
        else:
            await insert_challenge(match, code)
        return match

    async def reserved_code(self) -> TokenItemUse:
        wallet = await ensure_wallet("1")
        await purchase(wallet, TokenItem.CHALLENGE, "buy-code")
        use = await activate(wallet, TokenItem.CHALLENGE, "issue-code")
        return await owned_challenge_code("1", use.target)

    @staticmethod
    async def slots(user_id: str) -> list[str]:
        return (await Player.find_one({"user_id": user_id})).last_challenged

    @staticmethod
    async def recipient(match: Match) -> Participant:
        return (await Match.get(match.id)).participants[1]


class TestChallengeAcceptance(ChallengeCase):
    async def test_missing_sender_rolls_back_the_confirmation(self):
        match = await self.challenge()
        await Player.find_one({"user_id": "1"}).delete()

        with self.assertRaisesRegex(FinalError, "no longer registered"):
            await accept_challenge(match, NOW)

        self.assertFalse((await self.recipient(match)).confirmed)

    async def test_second_acceptance_is_refused_and_charges_the_sender_once(self):
        match = await self.challenge()

        await accept_challenge(match, NOW)
        with self.assertRaisesRegex(FinalError, "no longer awaiting acceptance"):
            await accept_challenge(match, NOW)

        self.assertTrue((await self.recipient(match)).confirmed)
        self.assertEqual(await self.slots("1"), [WEEK, ""])

    async def test_sender_without_a_weekly_slot_is_refused_and_keeps_the_code_reserved(self):
        code = await self.reserved_code()
        match = await self.challenge(code=code)
        await Player.find_one({"user_id": "1"}).update({"$set": {"last_challenged": [WEEK, WEEK]}})

        with self.assertRaisesRegex(FinalError, "both challenges this week"):
            await accept_challenge(match, NOW)

        recipient = await self.recipient(match)
        self.assertEqual((recipient.confirmed, recipient.matched_elo), (False, None))
        self.assertEqual((await TokenItemUse.get(code.id)).state, "reserved")

    async def test_concurrent_acceptances_cannot_share_the_senders_last_slot(self):
        await Player.find_one({"user_id": "1"}).update({"$set": {"last_challenged": [WEEK, ""]}})
        first = await self.challenge("first", recipient="2")
        second = await self.challenge("second", recipient="3")

        outcomes = await asyncio.gather(accept_challenge(first, NOW), accept_challenge(second, NOW),
                                        return_exceptions=True)

        self.assertEqual(sum(outcome is None for outcome in outcomes), 1)
        self.assertTrue(all(outcome is None or isinstance(outcome, FinalError) for outcome in outcomes))
        self.assertEqual(sorted([(await self.recipient(first)).confirmed, (await self.recipient(second)).confirmed]),
                         [False, True])
        self.assertEqual(await self.slots("1"), [WEEK, WEEK])

    async def test_acceptance_stores_the_elo_both_players_have_when_the_match_starts(self):
        match = await self.challenge()
        # The challenger played a ranked match while the invitation was pending.
        await Player.find_one({"user_id": "1"}).update({"$set": {"elo": 1040, "highest_elo": 1370}})

        await accept_challenge(match, NOW)

        stored = await Match.get(match.id)
        self.assertEqual([participant.matched_elo for participant in stored.participants], [1040, 998])
        self.assertEqual(stored.participants[0].highest_elo_at_match, 1370)

    async def test_legacy_acceptance_leaves_confirmation_tracking_unset(self):
        match = await self.challenge(tracking=False)

        await accept_challenge(match, NOW)

        recipient = await self.recipient(match)
        self.assertEqual((recipient.confirmed, recipient.confirmed_at, recipient.confirmation_method),
                         (True, None, None))

    async def test_tracked_acceptance_records_the_click_and_keeps_the_senders_time(self):
        match = await self.challenge()

        await accept_challenge(match, NOW)

        stored = await Match.get(match.id)
        self.assertEqual((stored.participants[1].confirmed_at, stored.participants[1].confirmation_method),
                         (NOW.timestamp(), "manual"))
        self.assertEqual((stored.participants[0].confirmed_at, stored.participants[0].confirmation_method),
                         (100.0, "ready"))

    async def test_purchased_code_is_consumed_exactly_once(self):
        code = await self.reserved_code()
        match = await self.challenge(code=code)

        await accept_challenge(match, NOW)
        with self.assertRaises(FinalError):
            await accept_challenge(match, NOW)

        self.assertEqual((await TokenItemUse.get(code.id)).state, "used")
        self.assertEqual(await self.slots("1"), [WEEK, ""])


class TestStrictDelete(ChallengeCase):
    async def test_only_the_call_that_removed_the_row_reports_a_strict_delete(self):
        for name, with_code in (("plain", False), ("reserved code", True)):
            with self.subTest(name):
                match = await self.challenge(f"strict-{name}", code=await self.reserved_code() if with_code else None)

                self.assertTrue(await delete_unreserved_match(match, pre_thread=True, missing_ok=False))
                self.assertFalse(await delete_unreserved_match(match, pre_thread=True, missing_ok=False))
                self.assertTrue(await delete_unreserved_match(match, pre_thread=True))


class TestAcceptedChallengeRecovery(ChallengeCase):
    async def test_confirmation_sweep_retries_accepted_challenges_without_a_thread(self):
        for token, is_challenge, confirmed in (
                ("accepted", True, (True, True)),
                ("sender-only", True, (True, False)),
                ("recipient-only", True, (False, True)),
                ("ranked", False, (True, True)),
        ):
            await Match(token=token, matched_time=NOW.timestamp(), is_challenge=is_challenge, participants=[
                Participant(user_id="1", districts=DISTRICTS, confirmed=confirmed[0]),
                Participant(user_id="2", districts=DISTRICTS, confirmed=confirmed[1]),
            ]).insert()
        cog = MatchCommands(MagicMock())

        with patch("elo_bot.extensions.match.lifecycle.confirm_match", new_callable=AsyncMock) as confirm:
            await cog.auto_match_confirm.callback.func(cog)

        self.assertEqual(sorted(call.args[1] for call in confirm.await_args_list), ["accepted", "ranked"])


class TestSeparateOccupancy(ChallengeCase):
    async def ranked(self, token: str, opponent: str, *, finished: bool = False) -> Match:
        result = ["3.100"] * 3 if finished else [None, None, None]
        match = Match(token=token, matched_time=NOW.timestamp(), thread=f"thread-{token}", participants=[
            Participant(user_id="1", districts=DISTRICTS, confirmed=True, result=result),
            Participant(user_id=opponent, districts=DISTRICTS, confirmed=True, result=result),
        ])
        await match.insert()
        return match

    async def test_a_ranked_match_and_a_challenge_only_block_their_own_kind(self):
        await self.ranked("ranked", "2")
        await self.challenge("pending", sender="3", recipient="4")

        self.assertIsNotNone(await is_player_occupied("1"))
        self.assertIsNone(await is_player_occupied("1", challenge=True))
        for player in ("3", "4"):
            with self.subTest(player=player):
                self.assertIsNone(await is_player_occupied(player))
                self.assertIsNotNone(await is_player_occupied(player, challenge=True))

    async def test_a_row_written_before_challenges_were_flagged_counts_as_ranked(self):
        match = await self.ranked("legacy", "2")
        await Match.get_pymongo_collection().update_one({"_id": match.id}, {"$unset": {"is_challenge": ""}})

        self.assertIsNotNone(await is_player_occupied("1"))
        self.assertIsNone(await is_player_occupied("1", challenge=True))

    async def test_unfinished_opponents_cover_both_kinds_and_skip_finished_matches(self):
        await self.ranked("open", "2")
        await self.ranked("done", "4", finished=True)
        await self.challenge("pending", sender="1", recipient="3")

        self.assertEqual(await unfinished_opponents("1"), {"2", "3"})


class TestOneChallengeAtATime(ChallengeCase):
    async def accept(self, match: Match, recipient: str) -> MagicMock:
        ctx = private_reply_context(MagicMock(
            spec=ipy.ComponentContext, author=MagicMock(id=int(recipient)), channel=None,
            custom_id=f"challenge_accept|{match.token}", send=AsyncMock(),
            message=MagicMock(embeds=[ipy.Embed(title="Challenge")])))
        cog = ChallengeCommands(MagicMock())
        with (patch("elo_bot.extensions.challenge.confirm_match", new=AsyncMock(return_value="42")),
              patch("elo_bot.extensions.challenge.edit_channel_message", new=AsyncMock())):
            await cog.challenge_accept_button.callback.func(cog, ctx)
        return ctx

    async def test_a_player_holding_invitations_from_before_the_limit_can_accept_only_one(self):
        now = datetime.now(UTC).timestamp()
        first = await self.challenge("first", sender="1", recipient="3", matched_time=now, override=True)
        second = await self.challenge("second", sender="2", recipient="3", matched_time=now, override=True)

        await self.accept(first, "3")
        refused = await self.accept(second, "3")

        self.assertEqual(private_reply(refused), f"{ERROR_EMOJI} You are already in another challenge.")
        self.assertTrue((await self.recipient(first)).confirmed)
        self.assertFalse((await self.recipient(second)).confirmed)
        self.assertEqual(await self.slots("2"), [])

    async def test_a_challenger_already_in_an_accepted_challenge_is_refused(self):
        now = datetime.now(UTC).timestamp()
        await self.challenge("accepted", sender="1", recipient="4", matched_time=now, accepted=True)
        legacy = await self.challenge("legacy", sender="1", recipient="5", matched_time=now, override=True)

        refused = await self.accept(legacy, "5")

        self.assertEqual(private_reply(refused), f"{ERROR_EMOJI} The challenger is already in another challenge.")
        self.assertFalse((await self.recipient(legacy)).confirmed)
