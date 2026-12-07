import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

import elo_bot.extensions.match.stakes as stakes
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI
from elo_bot.core.finals import FinalError
from elo_bot.extensions.match import MatchCommands
from tests._contexts import private_reply, private_reply_context

MATCH_ID = "0123456789abcdef01234567"


class TestMatchStakeReply(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.cog = MatchCommands(MagicMock())
        self.ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"stakereply|match|{MATCH_ID}|3", channel_id=42,
                             send=AsyncMock())
        self.ctx.message = MagicMock(id=900, timestamp=None, edited_timestamp=None)
        self.ctx.author = MagicMock(id=222)
        self.ctx.author.has_role.return_value = False
        private_reply_context(self.ctx)
        self.enterContext(patch.object(stakes.Match, "find_one", new=AsyncMock(
            return_value=MagicMock(id=MATCH_ID))))
        self.enterContext(patch.object(stakes.ParticipantStake, "get", new=AsyncMock()))
        self.enterContext(patch.object(stakes, "validate_stake_reply", return_value=MagicMock(amount=500)))
        self.set_stake = self.enterContext(patch.object(stakes, "set_stake", new=AsyncMock()))
        self.publish = self.enterContext(patch.object(stakes, "publish_stake", new=AsyncMock(return_value=True)))

    async def reply(self) -> None:
        callback = self.cog.match_stake_reply.callback
        await getattr(callback, "func", callback)(self.cog, self.ctx)

    async def test_published_reply_shows_only_on_the_offer(self) -> None:
        # Regression: Match and Pass also answered with a private receipt that repeated the updated offer.
        await self.reply()
        self.set_stake.assert_awaited_once()
        self.publish.assert_awaited_once()
        self.ctx.defer.assert_awaited_once_with(edit_origin=True)
        self.ctx.send.assert_not_awaited()
        self.ctx.client.http.post_followup.assert_not_awaited()

    async def test_saved_reply_whose_offer_update_failed_says_so_privately(self) -> None:
        self.publish.return_value = False
        await self.reply()
        self.assertEqual(private_reply(self.ctx), f"{IMPORTANT_EMOJI} Stake saved. The thread update is pending.")
        self.ctx.send.assert_not_awaited()

    async def test_refusal_answers_privately_without_editing_the_offer(self) -> None:
        self.set_stake.side_effect = FinalError("This stake offer is no longer open.")
        await self.reply()
        self.assertEqual(private_reply(self.ctx), f"{ERROR_EMOJI} This stake offer is no longer open.")
        self.publish.assert_not_awaited()
        self.ctx.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
