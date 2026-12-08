"""A live start that committed before its thread message was bound still gets an Abort control from recovery."""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from elo_bot.db import Match, Participant
from elo_bot.features.matches.recovery import _repair_match
from tests.integration._final_fixture import FinalMongoCase


class TestUnboundLiveStartRecovery(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.sent = MagicMock(id=900, pin=AsyncMock(), delete=AsyncMock())

        async def history(*, limit):
            return
            yield

        self.channel = MagicMock(send=AsyncMock(return_value=self.sent), history=history,
                                 fetch_message=AsyncMock(return_value=None))
        self.bot = MagicMock(fetch_channel=AsyncMock(return_value=self.channel), user=MagicMock(id=99))

    async def insert_live_start(self, started: int) -> Match:
        match = Match(token="TOKEN", matched_time=1, thread="42", is_war=False, times=[started, None],
                      hosts=["555", None], host_clans=["#CLAN", None], old_msgs=[None, None],
                      participants=[Participant(user_id="111"), Participant(user_id="222")])
        await match.insert()
        # Legacy rows predate message publications.
        await Match.get_pymongo_collection().update_one({"_id": match.id}, {"$unset": {"message_publications": ""}})
        return await Match.get(match.id)

    async def test_recovery_posts_and_binds_the_abort_control(self):
        match = await self.insert_live_start(int(datetime.now().timestamp()) - 600)
        await _repair_match(self.bot, match)

        stored = await Match.get(match.id)
        self.assertEqual(stored.old_msgs, [900, None])
        controls = [button.custom_id for row in self.channel.send.await_args.kwargs["components"]
                    for button in row.components]
        self.assertIn("match_abort|TOKEN|0", controls)
        self.assertEqual(self.channel.send.await_args.kwargs["embed"].title, "**Match Started**")
        self.sent.pin.assert_awaited_once()

    async def test_a_start_still_publishing_is_left_alone(self):
        match = await self.insert_live_start(int(datetime.now().timestamp()) - 5)
        await _repair_match(self.bot, match)

        self.channel.send.assert_not_awaited()
        self.assertEqual((await Match.get(match.id)).old_msgs, [None, None])
