"""Staff store partial results via Submit Result (and partially on a Final side's Store Result)."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import STAFF_ROLE
from elo_bot.db import Clan, HelperTask, Match, Participant, Player
from elo_bot.extensions.match import MatchCommands
from elo_bot.extensions.match.result_store import _end_stored_side_message, match_result_revision, side_result_revision
from elo_bot.features.hosting.self_hosted import invitations
from elo_bot.features.matches.messages import mark_match_message_ended
from elo_bot.features.hosting.war.result_store_ui import notify_stored_result
from elo_bot.features.matches.resources import free_clan, remove_helper_task_by_id
from elo_bot.features.queue.matching import autoqueue_completed_match_participants
from elo_bot.features.finals.lifecycle import confirm_bracket
from elo_bot.features.finals.matches import bind_thread, prepare_match
from tests.integration._final_fixture import FinalMongoCase
from tests.integration._final_ui_fixture import FinalUICase

OPENING_POST = 500
# Side 0 plays the war in clan #C0; the opponent may claim the same clan in the same thread once it is free.
SIDE_CLAN = "<#42> <@111> <t:1:R>"
OPPONENT_CLAN = "<#42> <@222> <t:2:R>"


def side_message() -> dict:
    """Discord's payload for side 0's bound war message; fresh each time, since interactions.py mutates it."""
    return {"id": "900", "channel_id": "42", "type": 0, "content": "", "timestamp": "2026-12-08T00:00:00+00:00",
            "author": {"id": "1", "username": "bot", "discriminator": "0", "avatar": None},
            "embeds": [{"title": "**Match Started**", "color": 0x00FF00}], "components": []}


class DiscordTransport:
    """Stands in for interactions.py's aiohttp session: each request takes the next queued status. A successful GET
    returns the side message; a successful PATCH returns it edited."""

    def __init__(self, *statuses: int | tuple[int, dict]):
        self.statuses = list(statuses)
        self.closed = False
        self.requests: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.requests.append((method, url, kwargs.get("json")))
        status = self.statuses.pop(0)
        if isinstance(status, tuple):
            status, body = status
        else:
            body = ({**side_message(), **(kwargs.get("json") or {})} if status == 200
                    else {"message": "Bad Gateway", "code": 0})

        class Response:
            headers = {"content-type": "application/json"}

            def __init__(self):
                self.status = status

            async def text(self, encoding=None):
                return json.dumps(body)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Response()


def staff_context(kind, custom_id: str, *, message_id: int = OPENING_POST, user: int = 300) -> MagicMock:
    ctx = MagicMock(spec=kind, custom_id=custom_id, send=AsyncMock(), send_modal=AsyncMock(), defer=AsyncMock())
    ctx.author = MagicMock(id=user)
    ctx.author.has_role.side_effect = lambda role: role == STAFF_ROLE
    ctx.channel.id = 42
    ctx.channel.name = "🟡 Match"
    ctx.message.id = message_id
    return ctx


class TestOpeningPostResultStore(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = MagicMock(fetch_user=AsyncMock(return_value=MagicMock(mention="<@111>")))
        self.cog = MatchCommands(self.bot)
        await self.insert_match()
        self.invite = self.enterContext(patch("elo_bot.extensions.match.result_store.invite_eligible_players",
                                              new=AsyncMock()))
        self.autoqueue = self.enterContext(patch(
            "elo_bot.extensions.match.result_store.autoqueue_completed_match_participants", new=AsyncMock()))
        self.helper_task = self.enterContext(patch(
            "elo_bot.extensions.match.result_store.remove_helper_task_by_id", new=AsyncMock()))
        self.notify = self.enterContext(patch(
            "elo_bot.extensions.match.result_store.result_store_ui.notify_stored_result", new=AsyncMock()))
        self.free = self.enterContext(patch("elo_bot.extensions.match.result_store.free_clan", new=AsyncMock()))
        self.side_message = self.enterContext(patch(
            "elo_bot.extensions.match.result_store._end_stored_side_message", new=AsyncMock()))
        self.effects = {"notice": self.notify, "side_message": self.side_message, "clan": self.free,
                        "helper": self.helper_task, "autoqueue": self.autoqueue}
        self.ended = self.enterContext(patch("elo_bot.extensions.match.result_store.mark_match_message_ended",
                                             new=AsyncMock()))
        self.retired = self.enterContext(patch("elo_bot.extensions.match.result_store.reject_outdated_match_control",
                                               new=AsyncMock()))

    async def insert_match(self) -> None:
        await Match.get_pymongo_collection().delete_many({})
        await Clan.get_pymongo_collection().delete_many({})
        await HelperTask.get_pymongo_collection().delete_many({})
        match = Match(token="TOKEN", matched_time=1, thread="42", thread_message_id=OPENING_POST,
                      participants=[Participant(user_id="111"), Participant(user_id="222")])
        await match.insert()
        # A legacy war played without a bot schedule or start: no message IDs, times, hosts, clans or owed
        # completions. Side 0 still holds its war clan and a Helper task, so completing it owes every step.
        await Match.get_pymongo_collection().update_one({"_id": match.id}, {"$unset": {
            "old_msgs": "", "times": "", "hosts": "", "result_completion_pending": "",
        }, "$set": {"host_clans": ["#C0", None]}})
        await Clan(tag="#C0", name="War clan", availability_str=SIDE_CLAN).insert()
        self.task = await HelperTask(thread="42", player_id="111", timestamp=1).insert()
        self.match_id = match.id

    async def open_form(self) -> ipy.Modal:
        ctx = staff_context(ipy.ComponentContext, "submit_button|TOKEN")
        await self.cog.result_submit_button.callback.func(self.cog, ctx)
        ctx.send.assert_not_awaited()
        return ctx.send_modal.await_args.args[0]

    async def submit(self, custom_id: str, player1: str = "", player2: str = "",
                     *, reply_error: Exception | None = None) -> MagicMock:
        ctx = staff_context(ipy.ModalContext, custom_id)
        ctx.send.side_effect = reply_error
        await self.cog.result_submit_modal.callback.func(self.cog, ctx, player1=player1, player2=player2)
        return ctx

    async def raw(self) -> dict:
        return await Match.get_pymongo_collection().find_one({"_id": self.match_id})

    def assert_each_effect_ran_once(self, *, failed: str | None = None) -> None:
        """Every completion effect succeeded exactly once; `failed` was also called once when it raised."""
        for step, effect in self.effects.items():
            self.assertEqual(effect.await_count, 2 if step == failed else 1, step)

    async def owed(self) -> dict:
        return (await self.raw()).get("result_completion_pending", {})

    def lose_the_receipt_of(self, step: str):
        """Fail the first write that clears `step` for side 0, after the step itself ran."""
        collection = Match.get_pymongo_collection()
        commit = collection.update_one
        failed = []

        async def lose(query, update, **kwargs):
            if update.get("$unset") == {f"result_completion_pending.0.{step}": ""} and not failed:
                failed.append(True)
                raise ConnectionError("disconnected")
            return await commit(query, update, **kwargs)

        return patch.object(collection, "update_one", new=lose)

    async def clan(self) -> str:
        return (await Clan.get_pymongo_collection().find_one({"tag": "#C0"}))["availability_str"]

    async def test_a_failed_reply_neither_skips_nor_repeats_the_sides_completion(self):
        # Regression: the completion ran after the reply, so a failed reply skipped it for good.
        error = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
        with self.assertRaises(ipy.errors.HTTPException):
            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80", reply_error=error)
        self.assert_each_effect_ran_once()
        self.assertEqual({}, await self.owed())

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        # The re-save only tries to end the side message again, which is idempotent.
        self.assert_each_effect_ran_once(failed="side_message")

    async def test_a_step_that_failed_runs_on_the_next_submission_and_no_other_step_repeats(self):
        for failing, effect in self.effects.items():
            with self.subTest(failing):
                await self.insert_match()
                for each in self.effects.values():
                    each.reset_mock(side_effect=True)
                effect.side_effect = [RuntimeError("Discord or Mongo went away"), None]

                ctx = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
                # Every other step still ran, the failed one stays owed, and staff get the normal reply.
                self.assert_each_effect_ran_once()
                self.assertEqual({"0": {failing: self.all_steps()[failing]}}, await self.owed())
                self.assertIn("Stored <@111>'s result.", ctx.send.await_args.args[0])

                await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
                self.assert_each_effect_ran_once(failed=failing)
                self.assertEqual({}, await self.owed())

    async def test_a_step_whose_receipt_was_lost_does_not_repeat(self):
        # The notice was sent, then the write recording it failed: its claim keeps it from being resent.
        collection = Match.get_pymongo_collection()
        commit = collection.update_one
        failed = []

        async def lose_the_notice_receipt(query, update, **kwargs):
            if update.get("$unset") == {"result_completion_pending.0.notice": ""} and not failed:
                failed.append(True)
                raise ConnectionError("disconnected")
            return await commit(query, update, **kwargs)

        with patch.object(collection, "update_one", new=lose_the_notice_receipt):
            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assert_each_effect_ran_once()
        # The claim the lost receipt left behind keeps the notice from being sent again.
        self.assertRegex((await self.owed())["0"]["notice"], r"^claimed [0-9a-f]{32}$")

    def all_steps(self) -> dict:
        return {"notice": True, "side_message": True, "clan": {"tag": "#C0", "availability": SIDE_CLAN},
                "helper": str(self.task.id), "autoqueue": True}

    async def test_completing_a_side_records_the_clan_occupancy_and_helper_task_it_releases(self):
        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        self.free.assert_awaited_once_with("#C0", expected_thread="42", expected_availability=SIDE_CLAN, locked=False)
        self.helper_task.assert_awaited_once_with(str(self.task.id))

    async def test_a_retry_leaves_the_clan_the_opponent_claimed_after_this_side_released_it(self):
        # Regression: the clan was released but the receipt was lost; the opponent then took the same clan in the
        # same thread, and the retry released the opponent's clan because it only checked the thread.
        self.free.side_effect = free_clan
        with self.lose_the_receipt_of("clan"):
            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        self.assertEqual("Available", await self.clan())
        await Clan.get_pymongo_collection().update_one({"tag": "#C0"}, {"$set": {"availability_str": OPPONENT_CLAN}})

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assertEqual(OPPONENT_CLAN, await self.clan())
        self.assertEqual({}, await self.owed())

    async def test_a_retry_keeps_a_helper_task_created_after_this_side_removed_its_own(self):
        # Regression: the side's task was deleted but the receipt was lost; a new task for the same thread and
        # player was then created, and the retry deleted it because it looked the task up by thread and player.
        self.helper_task.side_effect = remove_helper_task_by_id
        with self.lose_the_receipt_of("helper"):
            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        self.assertIsNone(await HelperTask.get(self.task.id))
        fresh = await HelperTask(thread="42", player_id="111", timestamp=2).insert()

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assertIsNotNone(await HelperTask.get(fresh.id))
        self.assertEqual({}, await self.owed())

    async def test_a_side_message_edit_that_failed_stays_owed_until_it_succeeds(self):
        # Regression: a failed edit (Discord 503) still cleared the step, so the side message never showed ended.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"old_msgs": [900, None]}})
        self.side_message.side_effect = _end_stored_side_message
        message = MagicMock()
        channel = MagicMock(fetch_message=AsyncMock(side_effect=[
            ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")), message]))
        self.bot.fetch_channel = AsyncMock(return_value=channel)

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        self.ended.assert_not_awaited()
        self.assertEqual({"0": {"side_message": True}}, await self.owed())

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
        self.ended.assert_awaited_once_with(message, require_confirmation=True)
        self.assertEqual({}, await self.owed())
        self.assert_each_effect_ran_once(failed="side_message")

    async def test_an_edit_discord_never_confirmed_stays_owed_until_a_retry_edits_the_message(self):
        # Regression: interactions.py retries a 502 three times and then returns no message; the step was cleared
        # though the side message still said Match Started.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"old_msgs": [900, None]}})
        client = ipy.Client()
        transport = DiscordTransport(502, 502, 502, 200)
        client.http._HTTPClient__session = transport
        message = ipy.Message.from_dict(side_message(), client)
        self.bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=message)))
        self.side_message.side_effect = _end_stored_side_message
        self.ended.side_effect = mark_match_message_ended
        no_wait = SimpleNamespace(**{**vars(asyncio), "sleep": AsyncMock()})

        with patch("interactions.api.http.http_client.asyncio", new=no_wait):
            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")
            self.assertEqual(3, len(transport.requests))
            self.assertEqual({"0": {"side_message": True}}, await self.owed())

            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assertEqual(4, len(transport.requests))
        method, url, payload = transport.requests[-1]
        self.assertEqual(("PATCH", "/channels/42/messages/900"), (method, url[url.index("/channels"):]))
        self.assertEqual("**Match Ended**", payload["embeds"][0]["title"])
        self.assertEqual({}, await self.owed())

    async def test_a_side_message_fetch_that_exhausted_its_retries_stays_owed_and_the_other_steps_finish(self):
        # Regression: with the side message uncached, three 502s on its GET made interactions.py decode None and
        # raise TypeError, so staff got the generic error and the clan, Helper task and autoqueue steps never ran.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"old_msgs": [900, None]}})
        client = ipy.Client()
        transport = DiscordTransport(502, 502, 502, 200, 200)
        client.http._HTTPClient__session = transport
        client.cache.place_channel_data({"id": "42", "type": 0, "guild_id": "1", "name": "war"})

        async def end_with_the_real_client(_bot, match, player):
            return await _end_stored_side_message(client, match, player)

        self.side_message.side_effect = end_with_the_real_client
        self.ended.side_effect = mark_match_message_ended
        no_wait = SimpleNamespace(**{**vars(asyncio), "sleep": AsyncMock()})

        with patch("interactions.api.http.http_client.asyncio", new=no_wait):
            ctx = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

            self.assertEqual(["3.100", "2.90", "2.80"], (await self.raw())["participants"][0]["result"])
            self.assertIn("Stored <@111>'s result.", ctx.send.await_args.args[0])
            self.assertEqual([("GET", "/channels/42/messages/900")] * 3,
                             [(method, url[url.index("/channels"):]) for method, url, _ in transport.requests])
            for step in ("notice", "clan", "helper", "autoqueue"):
                self.effects[step].assert_awaited_once()
            self.assertEqual({"0": {"side_message": True}}, await self.owed())

            await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assertEqual(["GET", "PATCH"], [method for method, _, _ in transport.requests[3:]])
        self.assertEqual("**Match Ended**", transport.requests[-1][2]["embeds"][0]["title"])
        self.assertEqual({}, await self.owed())
        self.assert_each_effect_ran_once(failed="side_message")

    async def test_a_failed_edit_of_the_clicked_side_message_still_saves_finishes_and_replies(self):
        # Regression: Store Result on the side's own message marked it ended before completion with an ordinary
        # edit, so a failed edit gave staff the generic error and skipped every completion step.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"old_msgs": [900, None]}})
        clicked = MagicMock()
        self.bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=clicked)))
        self.side_message.side_effect = _end_stored_side_message
        self.ended.side_effect = [ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")), None]

        async def store(prefilled: list) -> MagicMock:
            ctx = staff_context(ipy.ModalContext, f"store_modal|TOKEN|0|{side_result_revision(prefilled)}",
                                message_id=900)
            ctx.message = clicked
            clicked.id = 900
            await self.cog.result_store_modal.callback.func(self.cog, ctx, results="3.100\n2.90\n2.80")
            return ctx

        ctx = await store([None] * 3)

        self.assertEqual(["3.100", "2.90", "2.80"], (await self.raw())["participants"][0]["result"])
        for step in ("notice", "clan", "helper", "autoqueue"):
            self.effects[step].assert_awaited_once()
        self.assertEqual({"0": {"side_message": True}}, await self.owed())
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} You have stored the match result for <@111>.\n\n"
            f"{IMPORTANT_EMOJI} *Please kick the player out of the clan once the attacks are done!*\n"
            f"{IMPORTANT_EMOJI} *The match message could not be updated. Store this result again to retry.*",
            ephemeral=True)

        # Storing the same scores again from the side's message finishes the edit.
        retry = await store(["3.100", "2.90", "2.80"])

        self.assertEqual({}, await self.owed())
        self.assertEqual(2, self.ended.await_count)
        self.ended.assert_awaited_with(clicked, require_confirmation=True)
        self.assertNotIn("could not be updated", retry.send.await_args.args[0])
        self.assert_each_effect_ran_once(failed="side_message")

    def kick_reply(self, *notes: str, legacy_store_modal: bool = False) -> str:
        prefix = "You have stored the match result for <@111>." if legacy_store_modal else "Stored <@111>'s result."
        return (f"{SUCCESS_EMOJI} {prefix}\n\n"
                f"{IMPORTANT_EMOJI} *Please kick the player out of the clan once the attacks are done!*"
                + "".join(f"\n{IMPORTANT_EMOJI} *{note}*" for note in notes))

    async def test_an_autoqueue_that_discord_failed_stays_owed_and_the_next_save_queues_the_player(self):
        # Regression: the queue service logged the guild lookup's 503 and returned normally, so the step was cleared
        # and re-saving never queued the player.
        await Player(id="111", user_id="111", tag="#P111", elo=1000, highest_elo=1000, auto_queue="9999999999").insert()
        self.autoqueue.side_effect = autoqueue_completed_match_participants
        member = MagicMock()
        self.bot.fetch_guild = AsyncMock(side_effect=[
            ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")),
            MagicMock(fetch_member=AsyncMock(return_value=member))])
        queue = self.enterContext(patch("elo_bot.features.queue.matching.queue_player", new=AsyncMock()))

        first = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        first.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        self.assertEqual({"0": {"autoqueue": True}}, await self.owed())
        queue.assert_not_awaited()

        second = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        second.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        queue.assert_awaited_once_with(self.bot, member, priority=False)
        self.assertEqual({}, await self.owed())
        self.notify.assert_awaited_once()

    async def test_a_failed_autoqueue_hands_back_only_its_own_claim(self):
        # While this run's autoqueue fails, a newer run takes the step; handing the claim back must not re-owe it.
        collection = Match.get_pymongo_collection()

        async def newer_run_claims_then_this_attempt_fails(*_args):
            await collection.update_one({"_id": self.match_id},
                                        {"$set": {"result_completion_pending.0.autoqueue": "claimed newer"}})
            return False

        self.autoqueue.side_effect = newer_run_claims_then_this_attempt_fails
        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        self.assertEqual({"0": {"autoqueue": "claimed newer"}}, await self.owed())

    async def test_a_result_dm_discord_never_confirmed_stays_owed_and_the_next_save_sends_it(self):
        # Regression: after three 502s User.send() returns None, and the notice step was cleared as if delivered.
        client = ipy.Client()
        transport = DiscordTransport((200, {"id": "77", "type": 1, "recipients": [
            {"id": "111", "username": "p", "discriminator": "0", "avatar": None}]}), 502, 502, 502,
            (200, {**side_message(), "id": "901", "channel_id": "77", "embeds": []}))
        client.http._HTTPClient__session = transport
        user = client.cache.place_user_data({"id": "111", "username": "p", "discriminator": "0", "avatar": None})
        self.bot.fetch_user = AsyncMock(return_value=user)
        self.notify.side_effect = notify_stored_result
        no_wait = SimpleNamespace(**{**vars(asyncio), "sleep": AsyncMock()})

        with patch("interactions.api.http.http_client.asyncio", new=no_wait):
            first = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

            first.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
            self.assertEqual(4, len(transport.requests))
            self.assertEqual({"0": {"notice": True}}, await self.owed())

            second = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        second.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        method, url, payload = transport.requests[-1]
        self.assertEqual(("POST", "/channels/77/messages"), (method, url[url.index("/channels"):]))
        self.assertEqual("**Match Result Stored**", payload["embeds"][0]["title"])
        # This war was stored without districts: an empty Result field would make Discord reject the DM.
        self.assertFalse(payload["embeds"][0].get("fields"))
        self.assertEqual({}, await self.owed())
        for step in ("side_message", "clan", "helper", "autoqueue"):
            self.effects[step].assert_awaited_once()

    async def test_an_unconfirmed_self_host_invitation_does_not_skip_store_result_completion(self):
        await Player(id="111", user_id="111", tag="#P111", elo=1000, highest_elo=1000).insert()
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"old_msgs": [900, None]}})
        self.invite.side_effect = invitations.invite_eligible_players
        invitation_thread = MagicMock(send=AsyncMock(return_value=None))
        message = MagicMock()
        match_thread = MagicMock(fetch_message=AsyncMock(return_value=message))
        self.bot.fetch_channel = AsyncMock(side_effect=[invitation_thread, match_thread])
        self.bot.fetch_member = AsyncMock(return_value=MagicMock(has_role=MagicMock(return_value=False)))
        self.bot.http.request = AsyncMock(side_effect=ipy.errors.NotFound(
            SimpleNamespace(status=404, reason="Unknown Member"), discord_code=10007,
        ))
        self.side_message.side_effect = _end_stored_side_message

        with patch.object(invitations, "has_two_completed_matches", new=AsyncMock(return_value=True)):
            receipt = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        receipt.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        self.assertEqual(["3.100", "2.90", "2.80"], (await self.raw())["participants"][0]["result"])
        self.assertEqual({}, await self.owed())
        self.assert_each_effect_ran_once()
        self.ended.assert_awaited_once_with(message, require_confirmation=True)
        player = await Player.get("111")
        self.assertTrue(player.self_host_invitation_attempted)
        self.assertIsNone(player.self_host_invitation_message_id)

    async def test_re_saving_a_complete_legacy_side_without_a_marker_ends_its_message_or_warns(self):
        # Regression: a side completed before the marker existed could keep showing Match Started; re-saving it no
        # longer edited its message and said nothing.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {
            "old_msgs": [900, None], "participants.0.result": ["3.100", "2.90", "2.80"], "submitters": ["300", None],
        }})
        clicked = MagicMock(id=900)
        self.bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=clicked)))
        self.side_message.side_effect = _end_stored_side_message
        self.ended.side_effect = [ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable")), None]

        async def resave() -> MagicMock:
            ctx = staff_context(ipy.ModalContext,
                                f"store_modal|TOKEN|0|{side_result_revision(['3.100', '2.90', '2.80'])}",
                                message_id=900)
            ctx.message = clicked
            await self.cog.result_store_modal.callback.func(self.cog, ctx, results="3.100\n2.90\n2.80")
            return ctx

        first = await resave()

        first.send.assert_awaited_once_with(self.kick_reply(
            "The match message could not be updated. Store this result again to retry.",
            legacy_store_modal=True), ephemeral=True)
        self.assertNotIn("result_completion_pending", await self.raw())

        second = await resave()

        second.send.assert_awaited_once_with(self.kick_reply(legacy_store_modal=True), ephemeral=True)
        self.assertEqual(2, self.ended.await_count)
        self.ended.assert_awaited_with(clicked, require_confirmation=True)
        self.assertNotIn("result_completion_pending", await self.raw())
        for step in ("notice", "clan", "helper", "autoqueue"):
            self.effects[step].assert_not_awaited()

    async def test_a_side_owed_under_the_old_boolean_marker_loads_and_finishes_on_store_result(self):
        # A build stored one boolean per side; such a row failed validation, so the match could not even load.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {
            "participants.0.result": ["3.100", "2.90", "2.80"], "result_completion_pending": {"0": True, "1": False},
        }})
        self.assertEqual({"0": {"notice": True, "side_message": True, "autoqueue": True}, "1": {}},
                         (await Match.get(self.match_id)).result_completion_pending)

        await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        for step in ("notice", "side_message", "autoqueue"):
            self.effects[step].assert_awaited_once()
        # Which clan and Helper task the old marker meant is unknown, so neither is touched.
        self.free.assert_not_awaited()
        self.helper_task.assert_not_awaited()
        self.assertNotIn("0", await self.owed())

    async def test_concurrent_retries_send_the_notice_and_autoqueue_once(self):
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {
            "participants.0.result": ["3.100", "2.90", "2.80"],
            "result_completion_pending.0": self.all_steps(),
        }})

        async def slow(*_args, **_kwargs):
            for _ in range(3):
                await asyncio.sleep(0)

        for effect in self.effects.values():
            effect.side_effect = slow
        match = await Match.get(self.match_id)
        await asyncio.gather(*(self.cog._complete_stored_side(match, 0, MagicMock(), self.all_steps())
                               for _ in range(2)))

        self.notify.assert_awaited_once()
        self.autoqueue.assert_awaited_once()
        # Ending the side message, releasing the clan and removing the Helper task are conditional and idempotent,
        # so a concurrent retry may repeat them harmlessly.
        for step in ("side_message", "clan", "helper"):
            self.assertIn(self.effects[step].await_count, (1, 2), step)
        self.assertEqual({}, await self.owed())

    async def test_staff_store_partial_and_complete_sides_via_submit_result_modal(self):
        modal = await self.open_form()
        self.assertEqual(f"result_modal|TOKEN|{match_result_revision(await Match.get(self.match_id))}", modal.custom_id)
        self.assertFalse(modal.components[0].required)
        self.assertFalse(modal.components[1].required)

        partial = await self.submit(modal.custom_id, player1="3.100\n\n2.80")
        raw = await self.raw()
        self.assertEqual(["3.100", "", "2.80"], raw["participants"][0]["result"])
        self.assertEqual([None, None, None], raw["participants"][1]["result"])
        self.assertEqual([None, None], raw["submitters"])
        self.assertEqual(f"{SUCCESS_EMOJI} Scores saved.", partial.send.await_args.args[0])
        self.notify.assert_not_awaited()

        reopened = await self.open_form()
        self.assertEqual("3.100\n\n2.80", reopened.components[0].value)
        self.assertIsNone(reopened.components[1].value)

        complete = await self.submit(reopened.custom_id, player1="3.100\n2.90\n2.80")
        raw = await self.raw()
        self.assertEqual(["3.100", "2.90", "2.80"], raw["participants"][0]["result"])
        self.assertEqual("300", raw["submitters"][0])
        self.assertIn("Stored <@111>'s result.", complete.send.await_args.args[0])
        self.notify.assert_awaited_once()

        # Storing a partial score for side 1 leaves the already-completed side 0 untouched.
        second_side = await self.submit((await self.open_form()).custom_id,
                                        player1="3.100\n2.90\n2.80", player2="2.50")
        raw = await self.raw()
        self.assertEqual(["3.100", "2.90", "2.80"], raw["participants"][0]["result"])
        self.assertEqual(["2.50", "", ""], raw["participants"][1]["result"])
        self.assertEqual(["300", None], raw["submitters"])
        self.assertEqual(f"{SUCCESS_EMOJI} Scores saved.", second_side.send.await_args.args[0])
        self.notify.assert_awaited_once()
        self.side_message.assert_awaited_once()

        # Reopening drops trailing blank lines on side 1 so mobile edits do not append past district 3.
        reopened_again = await self.open_form()
        self.assertEqual("3.100\n2.90\n2.80", reopened_again.components[0].value)
        self.assertEqual("2.50", reopened_again.components[1].value)

        # A correction of a complete side stores the new scores without finishing the side again.
        await self.submit(reopened_again.custom_id, player1="3.100\n3.100\n2.80", player2="2.50")
        self.assertEqual(["3.100", "3.100", "2.80"], (await self.raw())["participants"][0]["result"])
        self.notify.assert_awaited_once()
        # The opening post keeps Submit Result: it is neither marked ended nor retired.
        self.ended.assert_not_awaited()
        self.retired.assert_not_awaited()

    async def test_staff_store_keeps_the_submitters_array_valid_on_a_legacy_war(self):
        collection = Match.get_pymongo_collection()
        row = await self.raw()
        del row["submitters"]
        await collection.delete_one({"_id": self.match_id})
        await collection.insert_one(row)

        receipt = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        receipt.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        raw = await self.raw()
        self.assertEqual(["3.100", "2.90", "2.80"], raw["participants"][0]["result"])
        self.assertEqual(["300", None], raw["submitters"])
        self.assertEqual(["300", None], (await Match.get(self.match_id)).submitters)
        self.assertEqual({}, await self.owed())

    async def test_staff_store_keeps_a_submitter_written_during_legacy_initialization(self):
        collection = Match.get_pymongo_collection()
        await collection.update_one({"_id": self.match_id}, {"$unset": {"submitters": ""}})
        commit = collection.update_one

        async def store_opponent_first(query, update, **kwargs):
            if update.get("$set") == {"submitters": [None, None]}:
                await commit({"_id": self.match_id}, {"$set": {"submitters": [None, "400"]}})
            return await commit(query, update, **kwargs)

        with patch.object(collection, "update_one", new=store_opponent_first):
            receipt = await self.submit((await self.open_form()).custom_id, "3.100\n2.90\n2.80")

        receipt.send.assert_awaited_once_with(self.kick_reply(), ephemeral=True)
        raw = await self.raw()
        self.assertEqual(["3.100", "2.90", "2.80"], raw["participants"][0]["result"])
        self.assertEqual(["300", "400"], raw["submitters"])

    async def test_staff_live_store_keeps_the_submitters_array_valid_on_a_legacy_match(self):
        collection = Match.get_pymongo_collection()
        row = await self.raw()
        del row["submitters"]
        row.update(is_war=False, times=[1, 1], old_msgs=[900, None])
        await collection.delete_one({"_id": self.match_id})
        await collection.insert_one(row)
        button = staff_context(ipy.ComponentContext, "match_result_store|TOKEN|0", message_id=900)
        await self.cog.result_store_button.callback.func(self.cog, button)
        modal = staff_context(ipy.ModalContext, button.send_modal.await_args.args[0].custom_id, message_id=900)

        await self.cog.result_store_modal.callback.func(self.cog, modal, results0="3.100\n2.90\n2.80", results1="2.90")

        modal.send.assert_awaited_once_with(f"{SUCCESS_EMOJI} Scores saved.", ephemeral=True)
        raw = await self.raw()
        self.assertEqual([["3.100", "2.90", "2.80"], ["2.90", "", ""]],
                         [participant["result"] for participant in raw["participants"]])
        self.assertEqual(["300", None], raw["submitters"])
        self.assertEqual(["300", None], (await Match.get(self.match_id)).submitters)

    async def test_scores_stored_concurrently_survive_and_the_opening_post_stays(self):
        custom_id = (await self.open_form()).custom_id
        collection = Match.get_pymongo_collection()
        commit = collection.update_one

        async def store_first(query, update, **kwargs):
            await commit({"_id": self.match_id}, {"$set": {"participants.0.result": ["1.50", None, None]}})
            return await commit(query, update, **kwargs)

        with patch.object(collection, "update_one", new=store_first):
            ctx = await self.submit(custom_id, "3.100\n2.90\n2.80")

        self.assertEqual(["1.50", None, None], (await self.raw())["participants"][0]["result"])
        ctx.send.assert_awaited_once_with(
            f"{ERROR_EMOJI} The match changed. Reopen **Submit Result** and try again.", ephemeral=True)
        self.retired.assert_not_awaited()
        self.notify.assert_not_awaited()

    async def test_stale_submit_modal_cannot_overwrite_scores_stored_after_it_opened(self):
        stale_id = (await self.open_form()).custom_id
        await Match.get_pymongo_collection().update_one(
            {"_id": self.match_id}, {"$set": {"participants.0.result": ["3.100", "2.90", "2.80"]}},
        )

        # Partial submit from the stale modal would have wiped player 1 back to blank; it must be refused.
        ctx = await self.submit(stale_id, player1="", player2="2.50")
        self.assertEqual(["3.100", "2.90", "2.80"], (await self.raw())["participants"][0]["result"])
        self.assertEqual([None, None, None], (await self.raw())["participants"][1]["result"])
        self.assertIn("scores changed", ctx.send.await_args.args[0].lower())

        # Complete submit from the stale modal is also refused before finalizing stale scores.
        self.bot.fetch_channel = AsyncMock(return_value=MagicMock(name="🟡 Match"))
        complete_ctx = await self.submit(stale_id, player1="1.10\n1.20\n1.30", player2="2.50\n2.60\n2.70")
        self.assertEqual(["3.100", "2.90", "2.80"], (await self.raw())["participants"][0]["result"])
        self.assertIsNone((await self.raw()).get("result_operation"))
        self.assertIn("scores changed", complete_ctx.send.await_args.args[0].lower())

    async def test_only_non_playing_staff_may_partial_store_via_submit_result(self):
        revision = match_result_revision(await Match.get(self.match_id))
        for label, user, roles in (("player with staff", 111, (STAFF_ROLE,)), ("no role", 300, ())):
            with self.subTest(label):
                ctx = staff_context(ipy.ModalContext, f"result_modal|TOKEN|{revision}", user=user)
                ctx.author.has_role.side_effect = lambda role, roles=roles: role in roles
                await self.cog.result_submit_modal.callback.func(
                    self.cog, ctx, player1="3.100\n3.100\n3.100", player2="",
                )
                self.assertEqual([None, None, None], (await self.raw())["participants"][0]["result"])
                self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))

    async def test_live_match_partial_store_saves_without_war_side_completion(self):
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$set": {"is_war": False}})

        ctx = await self.submit((await self.open_form()).custom_id, player1="3.100\n2.90\n2.80", player2="2.50")

        ctx.send.assert_awaited_once_with(f"{SUCCESS_EMOJI} Scores saved.", ephemeral=True)
        raw = await self.raw()
        self.assertEqual(["3.100", "2.90", "2.80"], raw["participants"][0]["result"])
        self.assertEqual(["2.50", "", ""], raw["participants"][1]["result"])
        self.assertEqual(["300", None], raw["submitters"])
        for effect in self.effects.values():
            effect.assert_not_awaited()
        self.assertEqual({}, await self.owed())


class TestFinalPartialResultStore(FinalUICase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.final = await confirm_bracket(self.final, "9")
        self.source = await prepare_match(self.final, "QF1")
        await self.source.set({"thread": "777", "old_msgs": [888, None]})
        await bind_thread(self.final, self.source, "777")
        self.match_cog = MatchCommands(self.bot)
        self.bot.fetch_user = AsyncMock(return_value=MagicMock(mention="<@1>"))

    async def test_a_final_war_side_stores_partial_districts(self):
        source = await Match.get(self.source.id)
        ctx = self.context(component=True)
        ctx.__class__ = ipy.ModalContext
        ctx.custom_id = f"store_modal|{source.token}|0|{side_result_revision(source.participants[0].result)}"
        ctx.message.id = 888
        ctx.channel.id = 777
        with patch("elo_bot.extensions.match.result_store.invite_eligible_players", new=AsyncMock()):
            await self.match_cog.result_store_modal.callback.func(self.match_cog, ctx, scores="3.100\n\n2.80")

        raw = await Match.get_pymongo_collection().find_one({"_id": self.source.id})
        self.assertEqual(["3.100", "", "2.80", "", "", "", ""], raw["participants"][0]["result"])
        self.assertEqual([None] * 7, raw["participants"][1]["result"])
        self.assertIn("You have stored the match result", ctx.send.await_args.args[0])
