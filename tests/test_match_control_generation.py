import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from pymongo.results import UpdateResult

import tests._stored_base_controls_fixture as fixtures
from elo_bot.config.ids import STAFF_ROLE
from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.db import Match, Player
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.extensions.match.result_store import side_result_revision
from tests._contexts import private_reply, private_reply_context
from tests._patch_sites import patch_sites


OWED = {"notice": True, "side_message": True, "helper": "0" * 24, "autoqueue": True}


class TestMatchControlGeneration(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        fixtures.StoredBaseControlsStateMixin.setUp(self)
        self.match.old_msgs = [200, None]
        self.match.times = [500, None]
        self.ctx.message.id = 100
        self.ctx.message.embeds = [ipy.Embed(title="**Match Scheduled**", fields=[
            ipy.EmbedField(name="**Time**", value="Old time"),
            ipy.EmbedField(name="**Host**", value="Old host"),
            ipy.EmbedField(name="**Host Clan**", value="Old clan"),
        ])]
        self.ctx.author = MagicMock(id=999, mention="<@999>", display_name="Host", roles=[MagicMock(id=STAFF_ROLE)])
        self.ctx.values = ["#CLAN"]
        self.ctx.send_modal = AsyncMock()
        self.bot.fetch_user = AsyncMock(return_value=MagicMock(mention="<@111>"))
        self.bot.coc_client.get_clan = AsyncMock(return_value=MagicMock(tag="#CLAN"))
        private_reply_context(self.ctx)

    async def test_old_host_clan_and_result_controls_cannot_target_new_message(self) -> None:
        for name, prefix in (
                ("host_match_button", "match_host"),
                ("host_clan_select", "host_clan_select"),
                ("result_store_button", "match_result_store"),
        ):
            with self.subTest(control=name):
                self.ctx.custom_id = f"{prefix}|TOKEN|0"
                self.ctx.responded = self.ctx.deferred = self.ctx.editing_origin = False
                for mock in (self.ctx.send, self.ctx.send_modal, self.ctx.defer, self.ctx.edit, self.ctx.message.edit):
                    mock.reset_mock()
                with (
                    patch.object(Match, "set", new_callable=AsyncMock) as write,
                    patch_sites(('elo_bot.extensions.match.base_store.try_reserve_resource_clan', 'elo_bot.extensions.match.hosting.try_reserve_resource_clan', 'elo_bot.features.matches.resources.try_reserve_resource_clan'), new=AsyncMock(return_value=MagicMock())),
                    patch_sites(('elo_bot.extensions.match.hosting.claim_resource_clan', 'elo_bot.features.matches.resources.claim_resource_clan'), new=AsyncMock(return_value=True)) as claim,
                ):
                    await getattr(self.cog, name).callback.func(self.cog, self.ctx)
                write.assert_not_awaited()
                claim.assert_not_awaited()
                self.ctx.send_modal.assert_not_awaited()
                # Answered before the old message is retired on the channel queue.
                self.assertTrue(self.ctx.defer.await_count or self.ctx.send.await_count)
                self.assertEqual(self.ctx.message.edit.await_args.kwargs["components"], [])
                self.ctx.edit.assert_not_awaited()

    async def test_locked_callbacks_answer_before_waiting_on_the_match_lock(self) -> None:
        for name, prefix in (("host_match_button", "match_host"), ("host_clan_select", "host_clan_select")):
            with self.subTest(control=name):
                self.ctx.custom_id = f"{prefix}|TOKEN|0"
                acknowledged = asyncio.Event()
                self.ctx.defer = AsyncMock(side_effect=lambda **_: acknowledged.set())
                self.ctx.responded = self.ctx.deferred = self.ctx.editing_origin = False
                async with asyncio.timeout(5):
                    async with match_message_lock(self.ctx.channel.id):
                        callback = asyncio.create_task(getattr(self.cog, name).callback.func(self.cog, self.ctx))
                        await acknowledged.wait()
                        self.assertFalse(callback.done())
                    await callback
                # A deferred update: the result shows on the match message, so no "thinking" reply is opened.
                self.ctx.defer.assert_awaited_once_with(edit_origin=True)

    async def test_already_open_old_result_modal_cannot_write_after_restart(self) -> None:
        self.ctx.custom_id = f"store_modal|TOKEN|0|{side_result_revision([None, None, None])}"
        with patch.object(Match, "set", new_callable=AsyncMock) as write:
            await self.cog.result_store_modal.callback.func(
                self.cog, self.ctx, results="3.100",
            )
        write.assert_not_awaited()
        self.assertEqual(self.ctx.message.edit.await_args.kwargs["components"], [])

    async def test_host_change_that_loses_its_run_cannot_report_success(self) -> None:
        self.ctx.message.id = 200
        self.ctx.custom_id = "match_host|TOKEN|0"
        collection = MagicMock(update_one=AsyncMock(return_value=UpdateResult({"n": 0}, True)))
        with patch.object(Match, "get_pymongo_collection", return_value=collection):
            await self.cog.host_match_button.callback.func(self.cog, self.ctx)
        query, update = collection.update_one.await_args.args
        self.assertEqual(query["old_msgs.0"], 200)
        self.assertEqual(query["times.0"], 500)
        self.assertEqual(update, {"$set": {"hosts.0": "999"}})
        self.assertIsNone(self.match.hosts[0])
        self.assertIn("latest match message", private_reply(self.ctx))

    async def test_result_modal_commit_rejects_restart_during_user_lookup(self) -> None:
        self.ctx.message.id = 200
        self.ctx.custom_id = f"store_modal|TOKEN|0|{side_result_revision([None, None, None])}"
        collection = MagicMock(update_one=AsyncMock(return_value=UpdateResult({"n": 0}, True)))
        with patch.object(Match, "get_pymongo_collection", return_value=collection):
            await self.cog.result_store_modal.callback.func(
                self.cog, self.ctx, results="3.100",
            )
        query, _ = collection.update_one.await_args.args
        self.assertEqual(query["old_msgs.0"], 200)
        self.assertEqual(query["times.0"], 500)
        self.assertEqual(self.match.participants[0].result, [None, None, None])
        self.assertNotIn(str(SUCCESS_EMOJI), self.ctx.send.await_args.args[0])

    async def test_current_result_modal_commits_results_and_submitter_together(self) -> None:
        self.ctx.message.id = 200
        self.ctx.message.embeds[0].title = "**Match Ended**"
        self.ctx.custom_id = f"store_modal|TOKEN|0|{side_result_revision([None, None, None])}"
        self.match.submitters = [None, None]
        collection = MagicMock(update_one=AsyncMock(return_value=UpdateResult({"n": 1}, True)))
        with (patch.object(Match, "get_pymongo_collection", return_value=collection),
              patch.object(Player, "find_one", new=AsyncMock(return_value=None)),
              patch("elo_bot.extensions.match.result_store._completion_steps",
                    new=AsyncMock(return_value=OWED)),
              patch.object(self.cog, "_complete_stored_side", new=AsyncMock()) as complete):
            await self.cog.result_store_modal.callback.func(
                self.cog, self.ctx, results="3.100\n2.90\n1.80",
            )
        # The score write also records every completion step the side now owes, and they run before the reply.
        collection.update_one.assert_awaited_once()
        _, update = collection.update_one.await_args.args
        self.assertEqual(update["$set"]["submitters.0"], "999")
        self.assertEqual(update["$set"]["result_completion_pending.0"], OWED)
        self.assertEqual(complete.await_args.args[3], OWED)
        self.assertEqual(self.match.participants[0].result, ["3.100", "2.90", "1.80"])
        self.assertIn(str(SUCCESS_EMOJI), self.ctx.send.await_args.args[0])


    async def test_current_host_control_clears_stale_publication_description(self) -> None:
        self.ctx.message.id = 200
        self.ctx.message._channel_id = int(self.match.thread)
        self.ctx.channel_id = int(self.match.thread)
        self.ctx.message.components = []
        self.ctx.message.embeds[0].description = "Updating…"
        self.ctx.custom_id = "match_host|TOKEN|0"
        collection = MagicMock(update_one=AsyncMock(return_value=UpdateResult({"n": 1}, True)),
                               find_one=AsyncMock(return_value={"_id": self.match.id}))
        with patch.object(Match, "get_pymongo_collection", return_value=collection):
            await self.cog.host_match_button.callback.func(self.cog, self.ctx)
        self.assertEqual(self.match.hosts[0], "999")
        payload = self.ctx.message.edit.await_args.kwargs["embed"]
        self.assertEqual(payload["description"], "")
        self.assertEqual(payload["fields"][1]["value"], "**[Host](<https://discordapp.com/users/999>)**")
        # The Host field is the confirmation; no private receipt repeats it.
        self.ctx.send.assert_not_awaited()
        self.ctx.client.http.post_followup.assert_not_awaited()

    async def test_host_saved_when_the_match_message_cannot_be_updated(self) -> None:
        # Regression: a failed thread edit after the host was saved fell through to the generic error, which
        # suggests nothing changed.
        self.ctx.message.id = 200
        self.ctx.message._channel_id = self.ctx.channel_id = int(self.match.thread)
        self.ctx.message.components = []
        self.ctx.message.edit.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        self.ctx.custom_id = "match_host|TOKEN|0"
        collection = MagicMock(update_one=AsyncMock(return_value=UpdateResult({"n": 1}, True)),
                               find_one=AsyncMock(return_value={"_id": self.match.id}))
        with patch.object(Match, "get_pymongo_collection", return_value=collection):
            await self.cog.host_match_button.callback.func(self.cog, self.ctx)
        self.assertEqual(self.match.hosts[0], "999")
        self.assertIn("You are the host of this match. The match message could not be updated.",
                      private_reply(self.ctx))


if __name__ == "__main__":
    unittest.main()
