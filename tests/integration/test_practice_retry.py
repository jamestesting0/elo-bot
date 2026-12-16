import asyncio  # noqa: ANYIO_OK - watcher under test is an asyncio task
import time
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
import interactions as ipy

from elo_bot.config.ids import GUILD_IDS
from elo_bot.core.token_items import TokenItem
from elo_bot.db import BaseLayout, BaseLink, Clan, Match, Participant, Player
from elo_bot.db.match_models import HelperBaseAssignment
from elo_bot.db.practice_retry_models import PracticeRetry
from elo_bot.db.token_models import TokenLedgerEntry, TokenWallet
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.hosting import practice_retry
from elo_bot.features.matches.resources import free_clan
from elo_bot.features.tokens.wallets import ensure_wallet
from tests.integration._final_fixture import FinalMongoCase

JOB_ID = "abcdef0123456789abcdef0123456789"
OTHER_CLAN_TAG = "#2RY0QP8GY"
CLAN_TAG = "#2JGGGR2QL"
DISTRICTS = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
LINK_1 = "https://link.clashofclans.com/?action=OpenLayout&id=TH1"
LINK_2 = "https://link.clashofclans.com/?action=OpenLayout&id=TH2"


class TestPracticeRetry(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await Clan(name="Balloon Moon", tag=OTHER_CLAN_TAG, availability_str="Available",
                   available_slots=["Slot 1", "Slot 2"]).insert()
        await Clan(name="Sen's Fortress", tag=CLAN_TAG, availability_str="Available",
                   available_slots=["Slot 1", "Slot 2"]).insert()
        await Player(id="1", user_id="1", tag="#P1", elo=1200, highest_elo=1200).insert()
        await Player(id="2", user_id="2", tag="#P2", elo=1200, highest_elo=1200).insert()
        self.layout = await BaseLayout(
            district="Barbarian Camp", link=LINK_1, image_url="https://img/1",
            quality="Great", expiration_date=time.time() + 3600,
        ).insert()
        self.match = await Match(
            token="retry-match",
            format="ordinary_three",
            matched_time=1.0,
            thread="700",
            host_clans=[CLAN_TAG, None],
            final_districts=list(DISTRICTS),
            normal_helper_assignments={
                "1:0": HelperBaseAssignment(layout_id=self.layout.id, link=LINK_1, assigned_at=1.0),
            },
            participants=[
                Participant(user_id="1", districts=list(DISTRICTS),
                            bases=[BaseLink(link=LINK_1, image="https://img/1", base_quality="Great")] * 3,
                            result=["2.85", "3.100", "2.70"]),
                Participant(user_id="2", districts=list(DISTRICTS),
                            bases=[
                                BaseLink(link=LINK_1, image="https://img/1", base_quality="Great"),
                                BaseLink(link=LINK_2, image="https://img/2", base_quality="Great"),
                                BaseLink(link="https://link.clashofclans.com/?action=OpenLayout&id=SUB",
                                         image="https://img/sub"),
                            ],
                            result=[None, None, None]),
            ],
        ).insert()

        self.requests: list[dict] = []
        self.cancels: list[str] = []
        self.eta = (200, {"estimate_start_at": time.time() + 5, "estimate_end_at": time.time() + 30})
        self.create = (201, {"id": JOB_ID})
        self.jobs = [("running", ["Setting up Barbarian Camp (1 of 1)"]), ("succeeded", ["Challenge posted"])]
        app = web.Application()
        app.router.add_get("/v1/eta", self.get_eta)
        app.router.add_post("/v1/jobs", self.create_job)
        app.router.add_get(f"/v1/jobs/{JOB_ID}", self.job_status)
        app.router.add_post(f"/v1/jobs/{JOB_ID}/cancel", self.cancel_job)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()

        self.thread_message = MagicMock(id=800)
        self.edits: list[dict] = []
        bot = MagicMock()
        bot.user = MagicMock(id=999)
        bot.fetch_channel = AsyncMock(return_value=MagicMock(fetch_message=AsyncMock(return_value=self.thread_message)))
        self.cog = MatchCommands(bot)
        self.cog.helper_api_base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.cog.helper_api_key = "test-key"
        self.enterContext(patch("elo_bot.integrations.helper_api.HELPER_POLL_INTERVAL_SECONDS", 0))
        self.enterContext(patch("elo_bot.features.hosting.practice_retry.is_raid_weekend", return_value=False))
        self.enterContext(patch("elo_bot.features.hosting.practice_retry.edit_channel_message",
                                new=AsyncMock(side_effect=lambda _msg, **kw: self.edits.append(kw))))
        practice_retry._STARTED_HERE.clear()

    async def get_eta(self, _request: web.Request) -> web.Response:
        status, body = self.eta
        return web.json_response(body, status=status)

    async def create_job(self, request: web.Request) -> web.Response:
        self.requests.append(await request.json())
        status, body = self.create
        return web.json_response(body, status=status)

    async def job_status(self, _request: web.Request) -> web.Response:
        status, events = self.jobs.pop(0) if len(self.jobs) > 1 else self.jobs[0]
        return web.json_response({
            "id": JOB_ID, "type": "host_war_match", "status": status, "created_at": 1.0,
            "started_at": 2.0, "finished_at": time.time() if status in {"succeeded", "failed", "cancelled"} else None,
            "events": [{"t": 3.0, "message": message} for message in events],
            "result": None, "error": "Link expired" if status == "failed" else None,
        })

    async def cancel_job(self, _request: web.Request) -> web.Response:
        self.cancels.append(JOB_ID)
        return web.json_response({})

    def _slash_ctx(self, user_id: str = "1", interaction_id: int = 100) -> tuple[MagicMock, MagicMock]:
        ctx = MagicMock(spec=ipy.SlashContext, id=interaction_id, guild_id=GUILD_IDS[0], channel_id=700,
                        defer=AsyncMock(), send=AsyncMock(),
                        channel=MagicMock(send=AsyncMock(return_value=self.thread_message)))
        ctx.author.id = int(user_id)
        ctx.author.display_name = "PlayerOne"
        ctx.author.has_role.return_value = False
        used = MagicMock(spec=ipy.ComponentContext, edit_origin=AsyncMock(), edit=AsyncMock())
        used.author.id = int(user_id)
        return ctx, used

    async def _wait_watchers(self) -> None:
        async with asyncio.timeout(5):
            while practice_retry._WATCHERS:
                await asyncio.gather(*practice_retry._WATCHERS.values())

    async def test_auto_buy_hosts_single_district_enforces_once_per_district_and_finishes(self):
        wallet = await ensure_wallet("1")  # starts with 5,000 tokens, 0 Retry Cards
        ctx, used = self._slash_ctx("1", interaction_id=101)
        with patch("elo_bot.features.hosting.practice_retry.confirm_prompt", new=AsyncMock(return_value=used)):
            await self.cog.match_retry.callback.func(self.cog, ctx, "Barbarian Camp")
        await self._wait_watchers()

        # Prefers the player's original match clan (Sen's Fortress) over earlier Available clans (Balloon Moon).
        self.assertEqual(self.requests, [{
            "type": "host_war_match", "requested_by": "1",
            "payload": {"host_clan_tag": CLAN_TAG, "player_tag": "#P1", "base_links": [LINK_1], "slot": 1},
        }])
        ctx.channel.send.assert_awaited_once()
        self.assertTrue(self.edits and self.edits[-1]["components"])
        updated_wallet = await TokenWallet.get(wallet.id)
        self.assertEqual(updated_wallet.balance, 4000)
        self.assertEqual(updated_wallet.inventory.get(TokenItem.RETRY, 0), 0)
        ledger = await TokenLedgerEntry.find({"wallet_id": wallet.id, "kind": "purchase"}).to_list()
        self.assertEqual(len(ledger), 1)
        self.assertEqual((ledger[0].item, ledger[0].amount), (TokenItem.RETRY, -1000))

        # Match-level clan cleanup by thread must NOT release an active Retry clan.
        self.assertFalse(await free_clan(CLAN_TAG, expected_thread="700"))
        clan = await Clan.find_one(Clan.tag == CLAN_TAG)
        self.assertTrue(clan.availability_str.endswith(" · Retry"))

        # Finish frees the clan and closes the open retry while keeping the per-district limit consumed.
        record = await PracticeRetry.find_one({"match_id": self.match.id, "district": "Barbarian Camp"})
        self.assertEqual(record.state, "ACTIVE")
        finish_ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"practice_retry_finish|{record.id}",
                               defer=AsyncMock(), edit_origin=AsyncMock(), send=AsyncMock())
        finish_ctx.author.id = 1
        finish_ctx.author.has_role.return_value = False
        await self.cog.practice_retry_finish.callback.func(self.cog, finish_ctx)
        self.assertEqual((await Clan.find_one(Clan.tag == CLAN_TAG)).availability_str, "Available")

        # Retrying the same district a second time is refused; retrying a different Helper district succeeds.
        ctx2, used2 = self._slash_ctx("1", interaction_id=102)
        await self.cog.match_retry.callback.func(self.cog, ctx2, "Barbarian Camp")
        self.assertIn("already retried", ctx2.send.await_args.args[0])

        self.jobs = [("succeeded", ["Posted"])]
        ctx3, used3 = self._slash_ctx("1", interaction_id=103)
        with patch("elo_bot.features.hosting.practice_retry.confirm_prompt", new=AsyncMock(return_value=used3)):
            await self.cog.match_retry.callback.func(self.cog, ctx3, "Balloon Lagoon")
        await self._wait_watchers()
        self.assertEqual((await TokenWallet.get(wallet.id)).balance, 3000)

    async def test_failed_helper_job_refunds_payment_frees_clan_and_restores_district_limit(self):
        wallet = await ensure_wallet("1")
        self.jobs = [("failed", ["Expired link"])]
        ctx, used = self._slash_ctx("1", interaction_id=201)
        with patch("elo_bot.features.hosting.practice_retry.confirm_prompt", new=AsyncMock(return_value=used)):
            await self.cog.match_retry.callback.func(self.cog, ctx, "Barbarian Camp")
        await self._wait_watchers()

        self.assertEqual((await TokenWallet.get(wallet.id)).balance, 5000)
        self.assertEqual((await Clan.find_one(Clan.tag == CLAN_TAG)).availability_str, "Available")
        refunds = await TokenLedgerEntry.find({"wallet_id": wallet.id, "kind": "refund"}).to_list()
        self.assertEqual(len(refunds), 1)
        self.assertEqual((refunds[0].item, refunds[0].amount), (TokenItem.RETRY, 1000))

        # Because the failed attempt cleared consumes_limit, retrying the same district with an owned card works.
        await TokenWallet.get_pymongo_collection().update_one(
            {"_id": wallet.id}, {"$set": {f"inventory.{TokenItem.RETRY}": 1}},
        )
        self.jobs = [("succeeded", ["Posted"])]
        ctx2, used2 = self._slash_ctx("1", interaction_id=202)
        with patch("elo_bot.features.hosting.practice_retry.confirm_prompt", new=AsyncMock(return_value=used2)):
            await self.cog.match_retry.callback.func(self.cog, ctx2, "Barbarian Camp")
        await self._wait_watchers()
        current_wallet = await TokenWallet.get(wallet.id)
        self.assertEqual(current_wallet.inventory.get(TokenItem.RETRY, 0), 0)
        self.assertEqual(current_wallet.balance, 5000)

    async def test_expiry_sweep_and_startup_recovery_reconcile_clans_and_refunds(self):
        wallet = await ensure_wallet("1")
        # Simulate a bot restart while a Helper job failed remotely.
        await TokenWallet.get_pymongo_collection().update_one(
            {"_id": wallet.id}, {"$set": {"balance": 4000}},
        )
        hold = "<#700> <@1> <t:1:R> · Retry"
        await Clan.get_pymongo_collection().update_one({"tag": CLAN_TAG}, {"$set": {"availability_str": hold}})
        record = await PracticeRetry(
            match_id=self.match.id, match_token="retry-match", thread_id="700", user_id="1",
            wallet_id=wallet.id, district="Barbarian Camp", clan_tag=CLAN_TAG, clan_name="Balloon Moon",
            slot=1, hold=hold, payment_kind="tokens", payment_price=1000, payment_key="restart-1",
            job_id=JOB_ID, state="QUEUED",
        ).insert()
        self.jobs = [("failed", ["Crash"])]
        await practice_retry.resume_practice_retries(self.cog)
        refreshed = await PracticeRetry.get(record.id)
        self.assertEqual((refreshed.state, refreshed.open, refreshed.consumes_limit, refreshed.refunded),
                         ("FAILED", False, False, True))
        self.assertEqual((await TokenWallet.get(wallet.id)).balance, 5000)
        self.assertEqual((await Clan.find_one(Clan.tag == CLAN_TAG)).availability_str, "Available")

        # Expired ACTIVE retry releases its clan during the sweep.
        await Clan.get_pymongo_collection().update_one({"tag": CLAN_TAG}, {"$set": {"availability_str": hold}})
        active = await PracticeRetry(
            match_id=self.match.id, match_token="retry-match", thread_id="700", user_id="1",
            player_name="PlayerOne", wallet_id=wallet.id, district="Balloon Lagoon", clan_tag=CLAN_TAG,
            clan_name="Sen's Fortress", slot=1, hold=hold, message_id="800", payment_kind="card",
            payment_price=1000, payment_key="active-1", job_id=JOB_ID, state="ACTIVE",
            expires_at=time.time() - 5,
        ).insert()
        await practice_retry.sweep_expired_practice_retries(self.cog.bot)
        done = await PracticeRetry.get(active.id)
        self.assertEqual((done.state, done.open, done.consumes_limit), ("SUCCEEDED", False, True))
        self.assertEqual((await Clan.find_one(Clan.tag == CLAN_TAG)).availability_str, "Available")
        self.assertEqual(self.edits[-1]["components"], [])
