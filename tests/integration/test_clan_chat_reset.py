import asyncio  # noqa: ANYIO_OK - the watcher under test is an asyncio task
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, LOADING_EMOJI, SUCCESS_EMOJI
from elo_bot.db import Clan
from elo_bot.db.chat_reset_models import ClanChatReset
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.hosting import chat_reset
import elo_bot.features.hosting.sequential.service as sequential_service
from elo_bot.features.matches import resources
from tests.integration._final_fixture import FinalMongoCase

JOB_ID = "0123456789abcdef0123456789abcdef"
TAG = "#2RY0QP8GY"
OTHER_TAG = "#2JGGGR2QL"


class TestClanChatReset(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await Clan(name="Balloon Moon", tag=TAG, availability_str="Available").insert()
        self.requests: list[dict] = []
        self.cancels: list[str] = []
        self.create = (201, {"id": JOB_ID})
        self.jobs = [("running", ["Sent 40/100 messages"], None, None),
                     ("succeeded", ["Sent 100/100 messages"], {"messages_sent": 100}, None)]
        self.status_code = 200
        self.cancel_status = 200
        self.seen_availability: list[str] = []
        self.before_status = AsyncMock()
        app = web.Application()
        app.router.add_post("/v1/jobs", self.create_job)
        app.router.add_get(f"/v1/jobs/{JOB_ID}", self.job_status)
        app.router.add_post(f"/v1/jobs/{JOB_ID}/cancel", self.cancel_job)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()

        self.cog = MatchCommands(MagicMock())
        self.cog.helper_api_base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.cog.helper_api_key = "test-key"
        self.message = MagicMock(id=800)
        self.ctx = MagicMock(spec=ipy.SlashContext, channel_id=700, send=AsyncMock(), defer=AsyncMock(),
                             channel=MagicMock(send=AsyncMock(return_value=self.message)))
        self.ctx.author.id = 500
        self.edits: list[tuple[str, object]] = []
        self.enterContext(patch("elo_bot.integrations.helper_api.HELPER_POLL_INTERVAL_SECONDS", 0))
        self.enterContext(patch("elo_bot.features.hosting.chat_reset.edit_channel_message",
                                new=AsyncMock(side_effect=self.edit)))

    async def create_job(self, request: web.Request) -> web.Response:
        self.assertEqual(request.headers.get("X-Api-Key"), "test-key")
        self.requests.append(await request.json())
        status, body = self.create
        return web.json_response(body, status=status)

    async def job_status(self, _request: web.Request) -> web.Response:
        await self.before_status()
        self.seen_availability.append(await self.availability())
        status, events, result, error = self.jobs.pop(0) if len(self.jobs) > 1 else self.jobs[0]
        return web.json_response({
            "id": JOB_ID, "type": "reset_clan_chat", "status": status, "created_at": 1.0, "started_at": 2.0,
            "finished_at": None, "events": [{"t": 3.0, "message": message} for message in events],
            "result": result, "error": error,
        }, status=self.status_code)

    async def cancel_job(self, _request: web.Request) -> web.Response:
        self.cancels.append(JOB_ID)
        return web.json_response({}, status=self.cancel_status)

    async def edit(self, message, *, content: str, components) -> MagicMock:
        self.assertIs(message, self.message)
        self.edits.append((content, components))
        return message

    async def availability(self) -> str:
        return (await Clan.find_one(Clan.tag == TAG)).availability_str

    async def reset_chat(self) -> None:
        await self.cog.match_helper_reset_chat.callback.func(self.cog, self.ctx, TAG)
        await self.watchers_finish()

    async def watchers_finish(self) -> None:
        async with asyncio.timeout(5):
            while chat_reset._WATCHERS:
                await asyncio.gather(*chat_reset._WATCHERS.values())

    async def open_resets(self) -> list[ClanChatReset]:
        return await ClanChatReset.find({"open": True}).to_list()

    async def latest_reset(self) -> ClanChatReset:
        return await ClanChatReset.find({"clan_tag": TAG}).sort("-created_at").first_or_none()

    def restarted_bot(self) -> MagicMock:
        bot = MagicMock()
        bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=self.message)))
        return bot

    def replies(self) -> list[str]:
        self.ctx.defer.assert_awaited_with(ephemeral=True)
        self.assertTrue(all(call.kwargs == {"ephemeral": True} for call in self.ctx.send.await_args_list))
        return [call.args[0] for call in self.ctx.send.await_args_list]

    async def test_reset_holds_the_clan_until_helper_finishes(self):
        await self.reset_chat()

        self.assertEqual(self.requests, [{
            "type": "reset_clan_chat", "requested_by": "500", "payload": {"host_clan_tag": TAG},
        }])
        self.assertEqual(self.replies(), [f"{LOADING_EMOJI} Chat reset queued. Progress is posted in this channel."])
        progress = self.ctx.channel.send.await_args
        self.assertEqual(progress.args, (
            f"{LOADING_EMOJI} Resetting **Balloon Moon** chat. Helper job `{JOB_ID}` is queued.",))
        self.assertTrue(progress.kwargs["components"].custom_id.startswith(f"{chat_reset.CANCEL_PREFIX}|"))
        # Every poll, including the one that saw the job succeed, found the clan held out of match use.
        self.assertEqual(len(self.seen_availability), 2)
        self.assertTrue(all(seen.startswith("Chat reset by <@500> <t:") for seen in self.seen_availability))
        self.assertEqual([content for content, _ in self.edits], [
            f"{LOADING_EMOJI} Resetting **Balloon Moon** chat. Helper job `{JOB_ID}` is running. "
            "Sent 40/100 messages.",
            f"{SUCCESS_EMOJI} **Balloon Moon** chat reset: Helper sent 100 messages.",
        ])
        self.assertEqual(self.edits[-1][1], [])
        self.assertEqual(await self.availability(), "Available")
        [record] = await ClanChatReset.find_all().to_list()
        self.assertEqual((record.open, record.job_id, record.job_status, record.last_event, record.outcome), (
            False, JOB_ID, "succeeded", "Sent 100/100 messages",
            f"{SUCCESS_EMOJI} **Balloon Moon** chat reset: Helper sent 100 messages."))
        self.assertIsNotNone(record.finished_at)

    async def test_a_clan_in_use_is_refused_without_asking_helper(self):
        for label, availability in (("match", "<#777> <@1> vs <@2> <t:1:R>"), ("locked", "Locked"),
                                    ("replay", "<#777> <t:1:R> · Replay")):
            with self.subTest(label):
                await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": availability}})
                self.ctx.send.reset_mock()
                await self.reset_chat()
                self.assertEqual(self.replies(), [
                    f"{ERROR_EMOJI} **Balloon Moon** is not available. Reset its chat once no match is using it.",
                ])
                self.assertEqual(await self.availability(), availability)
        self.assertEqual(self.requests, [])
        self.assertEqual(await ClanChatReset.find_all().to_list(), [])

    async def test_a_clan_being_claimed_is_refused(self):
        reservation = await resources.try_reserve_resource_clan(TAG)
        try:
            await self.reset_chat()
        finally:
            reservation.release()
        self.assertEqual(self.requests, [])
        self.assertEqual(await self.availability(), "Available")

    async def test_helper_refusing_the_job_frees_the_clan(self):
        for create, reply in (
            ((400, {"error": "Host account is not in that clan"}),
             f"{ERROR_EMOJI} Helper rejected the chat reset: Host account is not in that clan"),
            ((403, {"error": "forbidden"}), f"{ERROR_EMOJI} Helper could not queue the chat reset."),
            ((201, {"id": "not-a-job-id"}),
             f"{ERROR_EMOJI} Helper accepted the chat reset, but its job could not be confirmed. "
             "The reset is treated as failed and **Balloon Moon** is available again."),
        ):
            with self.subTest(create):
                self.create = create
                self.ctx.send.reset_mock()
                await self.reset_chat()
                self.assertEqual(self.replies(), [reply])
                self.assertEqual(await self.availability(), "Available")
                self.assertEqual(await self.open_resets(), [])
                self.assertEqual((await self.latest_reset()).outcome, reply)

    async def test_an_open_reset_of_the_clan_is_followed_instead_of_duplicated(self):
        self.create = (409, {"error": "conflict", "existing_job_id": JOB_ID, "existing_job_status": "running"})
        await self.reset_chat()
        self.assertEqual(self.edits[-1][0], f"{SUCCESS_EMOJI} **Balloon Moon** chat reset: Helper sent 100 messages.")
        self.assertEqual(await self.availability(), "Available")

    async def test_failed_and_cancelled_resets_free_the_clan_and_say_how_far_they_got(self):
        for terminal, outcome in (
            (("failed", ["Sent 60/100 messages"], None, "Clash disconnected"),
             f"{ERROR_EMOJI} Helper could not reset **Balloon Moon** chat: Clash disconnected. "
             "Last update: Sent 60/100 messages."),
            (("cancelled", ["Sent 30/100 messages"], None, None),
             f"{IMPORTANT_EMOJI} **Balloon Moon** chat reset cancelled. Last update: Sent 30/100 messages."),
        ):
            with self.subTest(terminal[0]):
                self.jobs = [terminal]
                self.edits.clear()
                await self.reset_chat()
                self.assertEqual(self.edits, [(outcome, [])])
                self.assertEqual(await self.availability(), "Available")

    async def test_release_leaves_a_clan_that_was_freed_and_claimed_meanwhile(self):
        # A manager freed the held clan from Clan Availability and a match claimed it before the reset ended.
        match_hold = "<#777> <@1> vs <@2> <t:1:R>"

        async def free_and_claim() -> None:
            await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": match_hold}})

        self.before_status.side_effect = free_and_claim
        self.jobs = [("succeeded", [], {"messages_sent": 100}, None)]

        await self.reset_chat()

        self.assertEqual(await self.availability(), match_hold)
        self.assertEqual(await self.open_resets(), [])

    async def test_lost_tracking_frees_the_clan_and_reports_a_failed_reset(self):
        self.status_code = 503
        await self.reset_chat()

        self.assertEqual(self.edits, [(
            f"{ERROR_EMOJI} Could not monitor Helper job `{JOB_ID}`: the status API was unavailable after three "
            "attempts. The reset is treated as failed and **Balloon Moon** is available again.", [])])
        self.assertEqual(await self.availability(), "Available")
        self.assertEqual(await self.open_resets(), [])
        self.assertEqual((await self.latest_reset()).outcome, self.edits[0][0])

    async def test_a_restart_cancels_the_open_reset_and_frees_the_clan(self):
        for cancel_status, job_status, outcome in (
            (200, "cancelled", f"{IMPORTANT_EMOJI} The bot restarted, so the **Balloon Moon** chat reset was stopped. "
                               "**Balloon Moon** is available again."),
            (503, "running", f"{ERROR_EMOJI} The bot restarted and Helper did not confirm stopping job `{JOB_ID}`. "
                             "The reset is treated as failed and **Balloon Moon** is available again."),
        ):
            with self.subTest(cancel_status):
                self.cancel_status = cancel_status
                self.cancels.clear()
                self.edits.clear()
                hold = "Chat reset by <@500> <t:1:R>"
                await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": hold}})
                await ClanChatReset(clan_tag=TAG, clan_name="Balloon Moon", hold=hold, requested_by="500",
                                    channel_id="700", job_id=JOB_ID, message_id="800", job_status="running").insert()
                bot = self.restarted_bot()

                await chat_reset.resume_chat_resets(self.cog, bot)

                self.assertEqual(self.cancels, [JOB_ID])
                self.assertEqual(self.seen_availability, [])  # the job is not followed
                bot.fetch_channel.assert_awaited_once_with("700")
                self.assertEqual(self.edits, [(outcome, [])])
                self.assertEqual(await self.availability(), "Available")
                self.assertEqual(await self.open_resets(), [])
                latest = await self.latest_reset()
                self.assertEqual((latest.job_status, latest.outcome), (job_status, outcome))

    async def test_a_restart_before_the_job_was_recorded_frees_the_clan_without_asking_again(self):
        hold = "Chat reset by <@500> <t:1:R>"
        await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": hold}})
        await ClanChatReset(clan_tag=TAG, clan_name="Balloon Moon", hold=hold, requested_by="500",
                            channel_id="700").insert()

        await chat_reset.resume_chat_resets(self.cog, MagicMock())

        self.assertEqual(self.requests, [])
        self.assertEqual(await self.availability(), "Available")
        self.assertEqual(await self.open_resets(), [])

    async def test_startup_leaves_a_reset_this_process_started(self):
        async def startup_runs_now() -> None:
            self.before_status.side_effect = None
            await chat_reset.resume_chat_resets(self.cog, self.restarted_bot())

        self.before_status.side_effect = startup_runs_now
        await self.reset_chat()

        # Startup neither cancelled the reset nor freed its clan: one watcher saw it held through two polls.
        self.assertEqual(self.cancels, [])
        self.assertEqual(len(self.seen_availability), 2)
        self.assertTrue(all(seen.startswith("Chat reset by <@500>") for seen in self.seen_availability))
        self.assertEqual([content for content, _ in self.edits][-1:],
                         [f"{SUCCESS_EMOJI} **Balloon Moon** chat reset: Helper sent 100 messages."])
        self.assertEqual(len(self.edits), 2)

    async def test_a_failed_progress_post_still_frees_the_clan_when_the_reset_ends(self):
        self.ctx.channel.send.side_effect = ipy.errors.HTTPException(response=MagicMock(status=500))
        await self.reset_chat()
        self.assertEqual(self.replies(), [
            f"{IMPORTANT_EMOJI} The chat reset is queued and tracked, but its progress message could not be posted. "
            "**Balloon Moon** becomes available when the reset ends.",
        ])
        self.assertEqual(self.edits, [])
        self.assertEqual(await self.availability(), "Available")
        self.assertEqual(await self.open_resets(), [])

    async def test_cancel_asks_helper_and_an_ended_reset_says_so(self):
        record = await ClanChatReset(clan_tag=TAG, clan_name="Balloon Moon", hold="x", requested_by="500",
                                     channel_id="700", job_id=JOB_ID).insert()
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"{chat_reset.CANCEL_PREFIX}|{record.id}",
                        defer=AsyncMock(), send=AsyncMock())

        await self.cog.clan_chat_reset_cancel.callback.func(self.cog, ctx)
        self.assertEqual(self.cancels, [JOB_ID])
        ctx.send.assert_awaited_once_with(
            f"{IMPORTANT_EMOJI} Cancellation requested. The progress message updates once Helper stops.",
            ephemeral=True)

        await record.set({"open": False})
        ctx.send.reset_mock()
        await self.cog.clan_chat_reset_cancel.callback.func(self.cog, ctx)
        self.assertEqual(self.cancels, [JOB_ID])
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} This chat reset has already ended.", ephemeral=True)

    async def add_reset(self, *, clan_tag=TAG, clan_name="Balloon Moon", created_at: float, open_: bool,
                        job_status=None, last_event=None, job_id=JOB_ID, outcome=None,
                        message_id=None) -> ClanChatReset:
        return await ClanChatReset(
            clan_tag=clan_tag, clan_name=clan_name, hold="Chat reset by <@500> <t:1:R>", requested_by="500",
            channel_id="700", job_id=job_id, created_at=created_at, open=open_, job_status=job_status,
            last_event=last_event, outcome=outcome, finished_at=None if open_ else created_at + 60,
            message_id=message_id,
        ).insert()

    async def test_helper_list_shows_chat_resets_by_state_and_clan(self):
        await self.add_reset(created_at=400, open_=True, job_status="running", last_event="open one")
        await self.add_reset(created_at=300, open_=False, job_status="failed", last_event="failed one")
        await self.add_reset(created_at=200, open_=False, job_status="succeeded", last_event="done one")
        await self.add_reset(clan_tag=OTHER_TAG, clan_name="Sen's Fortress", created_at=500, open_=True,
                             job_id=None, last_event="other clan")

        for state, clan, expected in (
            ("all", TAG, ["open one", "failed one", "done one"]),
            ("all", None, ["other clan", "open one", "failed one", "done one"]),
            ("open", None, ["other clan", "open one"]),
            ("failed", None, ["failed one"]),
            ("uncertain", None, ["other clan"]),
            # Nothing in this process follows either open reset.
            ("attention", None, ["other clan", "open one"]),
        ):
            with self.subTest(state=state, clan=clan):
                embed, _, total = await sequential_service.list_page(state, clan, 0)
                lines = embed.description.splitlines()
                self.assertEqual([line.split(" · ")[4] for line in lines], expected)
                self.assertEqual(total, 1)
        embed, _, _ = await sequential_service.list_page("all", TAG, 0)
        self.assertEqual(embed.description.splitlines()[0],
                         "⚠️ **Chat Reset** <#700> · **Balloon Moon** · open · Helper running · open one · "
                         "started <t:400:R>")
        self.assertTrue(embed.description.splitlines()[1].startswith("**Chat Reset** <#700> · **Balloon Moon** · "
                                                                     "ended · Helper failed"))

    async def status(self, *, export: bool = False) -> MagicMock:
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        self.cog.bot.fetch_channel = AsyncMock(return_value=MagicMock(
            fetch_message=AsyncMock(return_value=MagicMock(jump_url="https://discord.com/channels/1/700/800"))))
        await self.cog.match_helper_status.callback.func(self.cog, ctx, export=export, hidden=True, clan=TAG)
        return ctx

    @staticmethod
    def fields(ctx: MagicMock) -> dict[str, str]:
        return {field.name: field.value for field in ctx.send.await_args.kwargs["embed"].fields}

    async def test_helper_status_compares_the_latest_reset_with_helper(self):
        ctx = await self.status()
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} **Balloon Moon** has no chat reset.", ephemeral=True)

        hold = "Chat reset by <@500> <t:1:R>"
        await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": hold}})
        record = await self.add_reset(created_at=400, open_=True, job_status="queued", message_id=None)
        await record.set({"message_id": "800"})
        fields = self.fields(await self.status())
        self.assertIn(f"Reset `{record.id}` · **Balloon Moon**\nOpen · requested by <@500> <t:400:R>",
                      fields["**Reset**"])
        self.assertIn("⚠️ Not tracked. A bot restart stops it and frees the clan.", fields["**Reset**"])
        self.assertIn("[Progress message](https://discord.com/channels/1/700/800)", fields["**Reset**"])
        self.assertEqual(fields["**Clan**"], "✅ Held for this reset")
        self.assertEqual(fields["**Helper (saved)**"], f"Job `{JOB_ID}` · queued")
        self.assertEqual(fields["**Helper (live)**"], "⚠️ Differs from the saved state.\nrunning · Sent 40/100 messages")
        self.assertNotIn("**Outcome**", fields)

        outcome = f"{ERROR_EMOJI} Helper could not reset **Balloon Moon** chat: Clash disconnected."
        await record.set({"open": False, "job_status": "running", "outcome": outcome})
        await Clan.find_one(Clan.tag == TAG).update({"$set": {"availability_str": "Available"}})
        ctx = await self.status(export=True)
        fields = self.fields(ctx)
        self.assertEqual(fields["**Clan**"], "Availability: Available")
        self.assertEqual(fields["**Outcome**"], outcome)
        self.assertEqual(ctx.send.await_args.kwargs["file"].file_name, f"chat-reset-{record.id}.json")
