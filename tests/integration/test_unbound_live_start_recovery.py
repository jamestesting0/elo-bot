"""Recovery of thread messages: an unbound live start gets its Abort control, an old war schedule its Store Result."""
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy

from elo_bot.db import Match, Participant
from elo_bot.features.matches.controls import update_match_control
from elo_bot.features.matches.messages import MatchMessageState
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

    async def test_a_live_match_that_is_only_scheduled_gets_no_started_post(self):
        scheduled = int(datetime.now().timestamp()) - 600
        match = Match(token="TOKEN", matched_time=1, thread="42", is_war=False, times=[scheduled, None],
                      scheduled_times=[scheduled, None], old_msgs=[None, None],
                      participants=[Participant(user_id="111"), Participant(user_id="222")])
        await match.insert()
        await _repair_match(self.bot, await Match.get(match.id))

        self.channel.send.assert_not_awaited()
        self.assertEqual((await Match.get(match.id)).old_msgs, [None, None])

    async def test_a_legacy_match_without_message_ids_is_bound_as_a_list(self):
        match = await self.insert_live_start(int(datetime.now().timestamp()) - 600)
        await Match.get_pymongo_collection().update_one({"_id": match.id}, {"$unset": {"old_msgs": ""}})
        await _repair_match(self.bot, await Match.get(match.id))

        raw = await Match.get_pymongo_collection().find_one({"_id": match.id})
        self.assertEqual(raw["old_msgs"], [900, None])
        self.sent.pin.assert_awaited_once()


class TestScheduledWarControlRefresh(FinalMongoCase):
    async def test_an_old_war_schedule_post_gets_store_result(self):
        scheduled = int(datetime.now().timestamp()) + 3600
        match = Match(token="TOKEN", matched_time=1, thread="42", is_war=True, times=[scheduled, None],
                      scheduled_times=[scheduled, None], old_msgs=[700, None],
                      participants=[Participant(user_id="111"), Participant(user_id="222")])
        await match.insert()
        # Posted before scheduled war sides offered Store Result: Host, Start Match and Abort only.
        old_controls = [ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.GRAY, label="Host", custom_id="match_host|TOKEN|0"),
            ipy.Button(style=ipy.ButtonStyle.GRAY, label="Start Match", custom_id="scheduled_match_start|TOKEN|0"),
            ipy.Button(style=ipy.ButtonStyle.RED, label="Abort", custom_id="match_abort|TOKEN|0"),
        )]
        post = MagicMock(id=700, _channel_id=42, components=old_controls, edit=AsyncMock(),
                         embeds=[ipy.Embed(title="**Match Scheduled**", fields=[ipy.EmbedField("**Time**", "x")])])
        post.author.id = 99

        async def history(*, limit):
            yield post

        channel = MagicMock(history=history, send=AsyncMock(), fetch_message=AsyncMock(return_value=None))
        bot = MagicMock(fetch_channel=AsyncMock(return_value=channel), user=MagicMock(id=99))

        await _repair_match(bot, await Match.get(match.id))

        controls = [component.custom_id for row in post.edit.await_args.kwargs["components"]
                    for component in row.components]
        self.assertIn("match_result_store|TOKEN|0", controls)
        self.assertIn("scheduled_match_start|TOKEN|0", controls)
        channel.send.assert_not_awaited()


class TestLegacyStartBinding(FinalMongoCase):
    async def test_a_war_row_without_is_war_is_refused_and_left_unchanged(self):
        # Such a row may also lack the side arrays; a bound start's `times.0` write would turn them into objects.
        match = Match(token="TOKEN", matched_time=1, thread="42", is_war=True,
                      participants=[Participant(user_id="111"), Participant(user_id="222")])
        await match.insert()
        collection = Match.get_pymongo_collection()
        await collection.update_one({"_id": match.id}, {"$unset": {
            "is_war": "", "times": "", "hosts": "", "host_clans": "", "old_msgs": ""}})
        before = await collection.find_one({"_id": match.id})
        loaded = await Match.get(match.id)

        started = await update_match_control(loaded, MatchMessageState.capture(loaded, 0),
                                             {"times.0": 100, "hosts.0": "555", "host_clans.0": "#CLAN"})

        self.assertFalse(started)
        self.assertEqual(before, await collection.find_one({"_id": match.id}))
