# noqa: SIZE_OK - client, storage, ledger and lifecycle cases share one in-memory run and match store
import json
import time
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import aiohttp
import anyio
import interactions as ipy
from aiohttp import web
from beanie import PydanticObjectId
from pydantic import ValidationError
from pymongo.errors import AutoReconnect

import elo_bot.features.hosting.sequential.service as service
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.ids import PLAYER_ROLE, STAFF_ROLE
from elo_bot.db import Match, Participant
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun
from elo_bot.features.finals import result_ui
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.hosting.sequential import runs, scores, ui
from elo_bot.integrations.helper_api import (
    HelperJobCreateConflict,
    HelperJobCreated,
    HelperJobCreateRejected,
    HelperJobCreateUnavailable,
    HelperSequentialClient,
    HelperSequentialJob,
    HelperSequentialJobCreateRequest,
    HelperSequentialResult,
    HelperSequentialWarPayload,
    HelperTrackingFailure,
)

JOB_ID = "0123456789abcdef0123456789abcdef"
MATCH_ID = PydanticObjectId()
CODES = ["BC", "BL", "BW", "DC", "GQ", "SP", "GM"]
LINKS = [f"https://link/{code}" for code in CODES]


def get_path(document: dict, path: str):
    value = document
    for key in path.split("."):
        if isinstance(value, list):
            value = value[int(key)]
        elif isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return value


def set_path(document: dict, path: str, value) -> None:
    *parents, last = path.split(".")
    target = document
    for key in parents:
        target = target[int(key)] if isinstance(target, list) else target[key]
    if isinstance(target, list):
        target[int(last)] = value
    else:
        target[last] = value


def matches(document: dict, query: dict) -> bool:
    for path, expected in query.items():
        actual = get_path(document, path)
        if isinstance(expected, dict) and "$in" in expected:
            if actual not in expected["$in"]:
                return False
        elif isinstance(expected, dict) and "$ne" in expected:
            if actual == expected["$ne"]:
                return False
        elif actual != expected:
            return False
    return True


class FakeCollection:
    def __init__(self, *documents: dict) -> None:
        self.documents = list(documents)

    async def update_one(self, query: dict, update: dict) -> MagicMock:
        for document in self.documents:
            if matches(document, query):
                for path, value in update.get("$set", {}).items():
                    set_path(document, path, value)
                for path, value in update.get("$inc", {}).items():
                    set_path(document, path, (get_path(document, path) or 0) + value)
                for path, value in update.get("$push", {}).items():
                    document.setdefault(path, []).extend(value["$each"])
                return MagicMock(matched_count=1, modified_count=1)
        return MagicMock(matched_count=0, modified_count=0)


def run_document(**overrides) -> dict:
    document = {
        "_id": PydanticObjectId(), "match_id": MATCH_ID, "match_token": "TOKEN", "thread_id": "55",
        "final_id": "final", "final_node_id": "QF1", "final_contestant_revision": 1, "final_attempt": 1,
        "side": LIVE_SIDE, "host_clan_tag": "#CLAN", "player_tags": ["#P1", "#P2"],
        "districts": list(FINAL_DISTRICTS),
        "create_request": {"type": "host_sequential_live_match", "requested_by": "7", "payload": {
            "host_clan_tag": "#CLAN", "base_source": "links", "player_1_tag": "#P1", "player_2_tag": "#P2",
            "base_links_for_player_1": LINKS, "base_links_for_player_2": LINKS}},
        "requested_by": "7", "state": "ACTIVE", "open": True, "job_id": JOB_ID,
        "job_status": "running", "created_at": 1.0, "events": [], "poll_failures": 0,
    }
    document.update(overrides)
    return document


def as_run(document: dict) -> HelperSequentialRun:
    fields = {key: value for key, value in deepcopy(document).items() if key != "_id"}
    return HelperSequentialRun.model_construct(id=document["_id"], **fields)


def match_document(**overrides) -> dict:
    document = {
        "_id": MATCH_ID, "final_contestant_revision": 1, "final_attempt": 1, "final_superseded": False,
        "final_result_id": None, "final_result_operation": None,
        "participants": [{"result": [None] * 7}, {"result": [None] * 7}],
    }
    document.update(overrides)
    return document


def challenge(*, posted: bool = True, completed: bool = False, score: dict | None = None) -> dict:
    return {"posted_at": 10.0 if posted else None, "completed_at": 20.0 if completed else None,
            "closed_at": 30.0 if completed else None, "penalty_applicable": False,
            "score": score or {"status": "pending", "stars_gained": None, "destruction_gained": None, "attacks": []}}


def helper_result(completed: dict[str, list[str]], outcomes: list[dict], players=("player_1", "player_2")) -> dict:
    """Helper's sequential result: live challenges are keyed by player, single-player ones by district only."""
    challenges = {key: {code: challenge(completed=code in completed.get(key, [])) for code in CODES} for key in players}
    for outcome in outcomes:
        challenges[outcome["player"]][outcome["district"]]["score"] = outcome["score"]
    return {"active_round": 1, "active_districts": {key: CODES[0] for key in players},
            "challenges": challenges if len(players) > 1 else challenges["player_1"]}


def verified(code: str, player: str, stars: int = 3, destruction: float = 100.0) -> dict:
    return {"district": code, "player": player, "score": {
        "status": "complete", "stars_gained": stars, "destruction_gained": destruction, "attacks": [
            {"attack_number": 1, "invalid_replay": False, "selected_for_score": True, "stars": None, "destruction": 40.0},
            {"attack_number": 2, "invalid_replay": False, "selected_for_score": True, "stars": stars,
             "destruction": destruction},
        ]}}


class TestSequentialClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.status = 201
        self.body: dict = {"id": JOB_ID}
        self.received: list[dict] = []
        app = web.Application()
        app.router.add_post("/v1/jobs", self.handle_create)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base_url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def asyncTearDown(self) -> None:
        await self.runner.cleanup()

    async def handle_create(self, request: web.Request) -> web.Response:
        self.received.append(await request.json())
        return web.Response(status=self.status, text=json.dumps(self.body), content_type="application/json")

    async def test_continuation_flag_reaches_helper_over_http(self) -> None:
        run = as_run(run_document())
        initial = service._saved_create_request(run)
        continuation = service.continuation_request(run, list(FINAL_DISTRICTS[3:]), "9")
        async with aiohttp.ClientSession() as session:
            client = HelperSequentialClient(self.base_url, "key")
            await client.create(session, initial)
            await client.create(session, continuation)
        self.assertNotIn("send_instructions_in_chat", self.received[0]["payload"])
        self.assertIs(self.received[1]["payload"]["send_instructions_in_chat"], False)

    async def test_create_responses_map_to_outcomes(self) -> None:
        request = HelperSequentialJobCreateRequest(
            job_type="host_sequential_war_match", requested_by="7",
            payload=HelperSequentialWarPayload(host_clan_tag="#C", base_source="stored", player_tag="#P",
                                               districts=["Barbarian Camp"], slot=1, remove_bases_after=False),
        )
        capacity = "Sequential hosting needs at least two connected devices."
        cases = [
            (201, {"id": JOB_ID}, HelperJobCreated(id=JOB_ID)),
            (409, {"error": capacity}, HelperJobCreateRejected(error=capacity)),
            (409, {"error": "dup", "existing_job_id": JOB_ID, "existing_job_status": "running"},
             HelperJobCreateConflict(error="dup", existing_job_id=JOB_ID, existing_job_status="running")),
            (400, {"error": f"reserved_by_sequential_job:{JOB_ID}"},
             HelperJobCreateRejected(error=f"reserved_by_sequential_job:{JOB_ID}")),
            (503, {}, HelperJobCreateUnavailable()),
        ]
        async with aiohttp.ClientSession() as session:
            for status, body, expected in cases:
                with self.subTest(status=status, body=body):
                    self.status, self.body = status, body
                    outcome = await HelperSequentialClient(self.base_url, "key").create(session, request)
                    self.assertEqual(outcome, expected)

    def test_payload_cannot_mix_linked_and_stored_fields(self) -> None:
        with self.assertRaises(ValidationError):
            HelperSequentialWarPayload(host_clan_tag="#C", base_source="links", player_tag="#P",
                                       base_links=["https://x"], districts=["Barbarian Camp"])


class TestScoreStorage(unittest.IsolatedAsyncioTestCase):
    async def store(self, match: dict, run: dict, result: dict) -> list[str]:
        # The poll reads the match before storing, so it sees the slots as they were.
        read = Match.model_construct(participants=[Participant.model_construct(result=list(side["result"]))
                                                   for side in match["participants"]])
        with patch.object(scores.Match, "get_pymongo_collection", return_value=FakeCollection(match)):
            return await scores.store_verified_scores(as_run(run), HelperSequentialResult.model_validate(result), read)

    async def test_stored_scores_are_not_written_again_on_later_polls(self) -> None:
        match = match_document()
        result = helper_result({}, [verified("BC", "player_1"), verified("BC", "player_2", 2, 80.0)])
        collection = FakeCollection(match)
        collection.update_one = AsyncMock(side_effect=collection.update_one)
        with patch.object(scores.Match, "get_pymongo_collection", return_value=collection):
            for _ in range(3):
                read = Match.model_construct(participants=[Participant.model_construct(result=list(side["result"]))
                                                           for side in match["participants"]])
                await scores.store_verified_scores(as_run(run_document()), HelperSequentialResult.model_validate(result),
                                                   read)
        self.assertEqual(collection.update_one.await_count, 2)
        self.assertEqual([side["result"][0] for side in match["participants"]], ["3.100", "2.80"])

    async def test_live_district_is_stored_only_when_both_players_are_verified(self) -> None:
        match = match_document()
        result = helper_result({}, [verified("BC", "player_1"), verified("BC", "player_2", 2, 80.0),
                                    verified("BL", "player_1")])
        await self.store(match, run_document(), result)
        self.assertEqual(match["participants"][0]["result"][:2], ["3.100", None])
        self.assertEqual(match["participants"][1]["result"][:2], ["2.80", None])

    async def test_staff_entries_and_changed_pairings_are_never_overwritten(self) -> None:
        cases = {
            "staff entry": match_document(participants=[{"result": ["1.50"] + [None] * 6},
                                                        {"result": ["0.20"] + [None] * 6}]),
            "superseded": match_document(final_superseded=True),
            "new attempt": match_document(final_attempt=2),
            "recorded": match_document(final_result_id="QF1:1"),
        }
        result = helper_result({}, [verified("BC", "player_1"), verified("BC", "player_2")])
        for name, match in cases.items():
            with self.subTest(name):
                before = json.dumps(match["participants"])
                self.assertEqual(await self.store(match, run_document(), result), [])
                self.assertEqual(json.dumps(match["participants"]), before)

    async def test_fractional_destruction_is_left_for_staff(self) -> None:
        match = match_document()
        run = run_document(side=0, player_tags=["#P1"])
        await self.store(match, run, helper_result({}, [verified("BC", "player_1", 2, 85.5)], ("player_1",)))
        self.assertEqual(match["participants"][0]["result"][0], None)


    async def test_war_scores_from_the_single_player_shape_go_to_the_hosted_side(self) -> None:
        match = match_document()
        run = run_document(side=1, player_tags=["#P2"])
        await self.store(match, run, helper_result({}, [verified("BL", "player_1", 2, 85.0)], ("player_1",)))
        self.assertEqual(match["participants"][0]["result"][1], None)
        self.assertEqual(match["participants"][1]["result"][1], "2.85")


class TestLedger(unittest.TestCase):
    def test_runs_saved_in_the_previous_helper_format_still_read(self) -> None:
        legacy = {
            "stage": "FINISHED", "score_status": "incomplete", "label": "Finished - scores need review",
            "match": {"players": [{"key": "player_1", "tag": "#P1"}, {"key": "player_2", "tag": "#P2"}]},
            "completion": {"workflow_finished": True, "districts_completed": 1, "districts_total": 7, "rounds": [
                {"districts": {"player_1": code, "player_2": code},
                 "players": {key: {"posted": index < 2, "completed": index < 1, "closed": index < 1}
                             for key in ("player_1", "player_2")}}
                for index, code in enumerate(CODES)]},
            "score_outcomes": [
                {"district": "BC", "player": "player_1", "status": "verified",
                 "score": {"stars_gained": 3, "destruction_gained": 100.0}},
                {"district": "BC", "player": "player_2", "status": "unresolved", "cause": "replay_unavailable"},
            ],
        }
        run = as_run(run_document(snapshot=legacy, state="TERMINAL", open=False, last_polled_at=50.0))
        match = MagicMock(participants=[MagicMock(result=[None] * 7), MagicMock(result=[None] * 7)])

        self.assertEqual(runs.remaining_districts(match, [run]), list(FINAL_DISTRICTS[1:]))
        rows = ui.progress_embed(run, match).to_dict()["description"].splitlines()
        self.assertIn(f"{ui.IMPORTANT_EMOJI} **Barbarian Camp** · Attacked · Scores missing · `3⭐ 100%` · `-`",
                      rows)
        self.assertIn(f"{ui.CLASHING_SWORD_EMOJI} **Balloon Lagoon** · Challenge sent", rows)
        scores = ui.verified_versus_stored(run, runs.run_result(run), match)
        self.assertIn("unresolved (replay_unavailable)", scores)

    def test_remaining_skips_played_and_stored_districts_and_keeps_final_order(self) -> None:
        live = run_document(snapshot=helper_result({"player_1": ["BC", "BL"], "player_2": ["BC"]}, []))
        match = MagicMock(participants=[MagicMock(result=[None, None, "3.100", None, None, None, None]),
                                        MagicMock(result=[None, None, "2.90", None, None, None, None])])
        self.assertEqual(runs.remaining_districts(match, [as_run(live)]),
                         ["Balloon Lagoon", "Dragon Cliffs", "Golem Quarry", "Skeleton Park", "Goblin Mines"])

    def test_different_player_orders_keep_partly_played_districts_in_continuation(self) -> None:
        snapshot = helper_result({"player_1": ["BC", "BL"], "player_2": ["BL", "BW"]}, [])
        snapshot["challenges"]["player_2"]["BC"] = challenge(posted=False)
        run = as_run(run_document(snapshot=snapshot))
        match = MagicMock(participants=[MagicMock(result=[None] * 7), MagicMock(result=[None] * 7)])
        self.assertEqual(runs.remaining_districts(match, [run]),
                         [district for district in FINAL_DISTRICTS if district != "Balloon Lagoon"])
        result = HelperSequentialResult.model_validate(snapshot)
        self.assertEqual(runs.district_states(result)["BC"], "in progress")
        self.assertEqual(runs.district_states(result)["BL"], "played")

    def test_continuation_sends_only_remaining_links_in_final_order(self) -> None:
        request = service.continuation_request(as_run(run_document()), ["Dragon Cliffs", "Goblin Mines"], "9")
        self.assertEqual(request.payload.base_links_for_player_1, [LINKS[3], LINKS[6]])
        self.assertEqual(request.payload.base_links_for_player_2, [LINKS[3], LINKS[6]])
        self.assertEqual(request.requested_by, "9")
        self.assertNotIn("base_source", request.model_dump(exclude_none=True)["payload"])

    def test_final_continuations_suppress_instructions_for_each_sequential_job(self) -> None:
        cases = [
            ("host_sequential_war_match", {
                "host_clan_tag": "#CLAN", "base_source": "links", "player_tag": "#P1", "base_links": LINKS,
            }),
            ("host_sequential_live_match", {
                "host_clan_tag": "#CLAN", "player_1_tag": "#P1", "player_2_tag": "#P2",
                "base_links_for_player_1": LINKS, "base_links_for_player_2": LINKS,
            }),
            ("host_sequential_live_match_on_stored", {
                "host_clan_tag": "#CLAN", "player_1_tag": "#P1", "player_2_tag": "#P2",
                "districts": list(FINAL_DISTRICTS), "remove_bases_after": False,
            }),
        ]
        for job_type, payload in cases:
            with self.subTest(job_type=job_type):
                saved = {"type": job_type, "requested_by": "7", "payload": payload}
                initial = HelperSequentialJobCreateRequest.model_validate(saved)
                self.assertNotIn("send_instructions_in_chat", initial.model_dump(by_alias=True, exclude_none=True)["payload"])
                request = service.continuation_request(as_run(run_document(create_request=saved)),
                                                       list(FINAL_DISTRICTS[3:]), "9")
                self.assertIs(request.model_dump(by_alias=True, exclude_none=True)["payload"].get(
                    "send_instructions_in_chat"), False)

    def test_second_continuation_slices_the_shortened_request(self) -> None:
        first = service.continuation_request(as_run(run_document()), list(FINAL_DISTRICTS[3:]), "9")
        shortened = run_document(create_request=first.model_dump(by_alias=True, exclude_none=True),
                                 districts=list(FINAL_DISTRICTS[3:]))
        second = service.continuation_request(as_run(shortened), list(FINAL_DISTRICTS[5:]), "9")
        self.assertEqual(second.payload.base_links_for_player_1, LINKS[5:])

    def test_stored_live_continuation_uses_current_type_for_old_and_new_runs(self) -> None:
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                payload = {
                    "host_clan_tag": "#CLAN", "player_1_tag": "#P1", "player_2_tag": "#P2",
                    "districts": list(FINAL_DISTRICTS), "remove_bases_after": False, "attacks_first": "#P2",
                }
                job_type = "host_sequential_live_match_on_stored"
                if legacy:
                    job_type = "host_sequential_live_match"
                    payload["base_source"] = "stored"
                saved = {"type": job_type, "requested_by": "7", "payload": payload}
                run = as_run(run_document(create_request=saved))
                remaining = ["Dragon Cliffs", "Goblin Mines"]
                request = service.continuation_request(run, remaining, "9")
                self.assertEqual(request.model_dump(by_alias=True, exclude_none=True), {
                    "type": "host_sequential_live_match_on_stored", "requested_by": "9", "payload": {
                        "host_clan_tag": "#CLAN", "player_1_tag": "#P1", "player_2_tag": "#P2",
                        "districts": remaining, "remove_bases_after": False, "attacks_first": "#P2",
                        "send_instructions_in_chat": False,
                    },
                })
                self.assertEqual(run.create_request, saved)


class TestWatcher(unittest.IsolatedAsyncioTestCase):
    async def test_recovers_from_database_and_discord_outages_and_removes_finished_task(self) -> None:
        run_id = PydanticObjectId()
        bot = MagicMock()
        unavailable = ipy.errors.HTTPException(SimpleNamespace(status=503, reason="Unavailable"))
        active = SimpleNamespace(open=True, state="ACTIVE", poll_failures=0, terminal_cleanup=None)
        closed = SimpleNamespace(open=False, state="ENDED", terminal_cleanup=None)
        errors = [AutoReconnect("offline")] * 6 + [unavailable]
        with (
            patch.object(service, "sync_run", new=AsyncMock(side_effect=[*errors, active, unavailable, closed])) as sync,
            patch.object(service.anyio, "sleep", new_callable=AsyncMock) as sleep,
            self.assertLogs(level="ERROR"),
            anyio.fail_after(5),
        ):
            service.start_watcher(bot, run_id)
            await service._WATCHERS[run_id]

        self.assertNotIn(run_id, service._WATCHERS)
        self.assertEqual(sync.await_args_list, [call(bot, run_id)] * 10)
        self.assertEqual(sleep.await_args_list, [
            *[call(min(service.POLL_INTERVAL_SECONDS * 2 ** attempt, service.MAX_POLL_BACKOFF_SECONDS))
              for attempt in range(len(errors))],
            call(service.POLL_INTERVAL_SECONDS), call(service.POLL_INTERVAL_SECONDS),
        ])

    async def test_restart_selects_active_jobs_and_terminal_cleanup(self) -> None:
        bot = MagicMock()
        active = as_run(run_document())
        terminal = as_run(run_document(state="TERMINAL", open=False, terminal_cleanup="finish"))
        query = MagicMock(to_list=AsyncMock(return_value=[active, terminal]))
        with patch.object(HelperSequentialRun, "find", return_value=query) as find, patch.object(
            service, "start_watcher",
        ) as start:
            await service.restart_watchers(bot)
        find.assert_called_once_with({"$or": [
            {"open": True, "state": "ACTIVE", "job_id": {"$type": "string"}},
            {"open": False, "terminal_cleanup": {"$in": ["finish", "rollback"]}},
        ]})
        self.assertEqual(start.call_args_list, [call(bot, active.id), call(bot, terminal.id)])

    async def test_stale_reason_requests_only_final_state(self) -> None:
        final_id = PydanticObjectId()
        run = SimpleNamespace(final_id=str(final_id))
        with patch.object(service.EloFinal, "find_one", new_callable=AsyncMock) as lookup:
            lookup.return_value = SimpleNamespace(state="CANCELLED")
            self.assertIsNotNone(await service.stale_reason(run, MagicMock()))

        self.assertEqual(lookup.await_args.args, ({"_id": final_id},))
        self.assertEqual(set(lookup.await_args.kwargs["projection_model"].model_fields), {"state"})


class TestLifecycle(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.document = run_document(state="CREATING", job_id=None)
        self.collection = FakeCollection(self.document)
        self.enterContext(patch.object(HelperSequentialRun, "get_pymongo_collection", return_value=self.collection))
        self.enterContext(patch.object(HelperSequentialRun, "get",
                                       new=AsyncMock(side_effect=lambda _id: as_run(self.document))))
        self.rollback = self.enterContext(patch.object(service, "rollback_first_run",
                                                       new=AsyncMock(return_value="\n\nMatch aborted.")))
        self.publish = self.enterContext(patch.object(service, "publish_progress", new=AsyncMock()))
        self.enterContext(patch.object(service, "progress_message", new=AsyncMock(return_value=None)))
        self.watch = self.enterContext(patch.object(service, "start_watcher"))
        self.scoreboard = self.enterContext(patch.object(service, "refresh_live_scoreboard", new=AsyncMock()))
        self.ctx = MagicMock(author=MagicMock(id=7), channel=MagicMock(id=55), send=AsyncMock())

    async def test_create_outcomes_set_state_rollback_and_watching(self) -> None:
        cases = [
            (HelperJobCreated(id=JOB_ID), None, "ACTIVE", True, False),
            (HelperJobCreateRejected(error="clan_has_open_job:x"), None, "TERMINAL", False, True),
            (HelperJobCreateRejected(error="busy"), PydanticObjectId(), "TERMINAL", False, False),
            (HelperJobCreateUnavailable(), None, "UNCERTAIN", False, False),
        ]
        for outcome, previous, state, watched, rolled_back in cases:
            with self.subTest(outcome=type(outcome).__name__, continuation=previous is not None):
                self.document.update(state="CREATING", open=True, job_id=None, previous_run_id=previous)
                self.watch.reset_mock()
                self.rollback.reset_mock()
                with patch.object(runs, "is_final_match", return_value=True):
                    await service.apply_create_outcome(MagicMock(), self.ctx, as_run(self.document), outcome)
                self.assertEqual(self.document["state"], state)
                self.assertEqual(self.watch.called, watched)
                self.assertEqual(self.rollback.await_count == 1, rolled_back or previous is not None)

    async def test_unpublished_progress_still_tracks_the_accepted_job(self) -> None:
        failure = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"), "Missing")
        self.publish.side_effect = failure
        await service.apply_create_outcome(MagicMock(), self.ctx, as_run(self.document), HelperJobCreated(id=JOB_ID))
        self.assertEqual(self.document["state"], "ACTIVE")
        self.watch.assert_called_once()
        self.assertIn("/match helper recover", self.ctx.send.await_args.args[0])

    async def test_recovers_legacy_stored_live_job_without_resubmitting_its_legacy_payload(self) -> None:
        rejected = HelperJobCreateRejected(error=f"reserved_by_sequential_job:{JOB_ID}")
        payload = {
            "host_clan_tag": "#CLAN", "player_1_tag": "#P1", "player_2_tag": "#P2",
            "base_source": "stored", "districts": list(FINAL_DISTRICTS),
        }
        self.document.update(state="UNCERTAIN", create_request={
            "type": "host_sequential_live_match", "requested_by": "7", "payload": payload,
        })
        existing = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match_on_stored", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": helper_result({}, []),
        })
        client = MagicMock(create=AsyncMock(return_value=rejected), read=AsyncMock(return_value=existing))
        with (
            patch.object(service, "helper_client", return_value=client),
            patch.object(service, "choose", new=AsyncMock(return_value=MagicMock(custom_id="seq_adopt"))),
        ):
            await service.adopt_uncertain(MagicMock(), self.ctx, as_run(self.document))
        sent = client.create.await_args.args[1].model_dump(by_alias=True, exclude_none=True)
        self.assertEqual(sent["type"], "host_sequential_live_match_on_stored")
        self.assertNotIn("base_source", sent["payload"])
        self.assertEqual((self.document["state"], self.document["job_id"]), ("ACTIVE", JOB_ID))
        self.rollback.assert_not_awaited()

    async def test_stale_replay_recovery_confirmation_cannot_queue_another_helper_job(self) -> None:
        self.document.update(state="UNCERTAIN", replay_baseline={"Barbarian Camp": ["2.70", "1.40"]})
        opened = as_run(self.document)

        async def confirm_after_another_staff_member_closed_the_run(*args, **kwargs):
            self.document.update(state="TERMINAL", open=False, job_id=JOB_ID, job_status="succeeded")
            return MagicMock(custom_id="seq_adopt")

        helper = MagicMock(create=AsyncMock(return_value=HelperJobCreated(id=JOB_ID)))
        with (
            patch.object(service, "choose", new=AsyncMock(side_effect=confirm_after_another_staff_member_closed_the_run)),
            patch.object(service, "helper_client", return_value=helper),
        ):
            await service.adopt_uncertain(MagicMock(), self.ctx, opened)

        helper.create.assert_not_awaited()
        self.watch.assert_not_called()
        self.assertEqual(self.document["state"], "TERMINAL")
        self.assertIn("changed", self.ctx.send.await_args.args[0])

    async def test_uncertain_run_does_not_adopt_another_matchs_job_in_the_same_clan(self) -> None:
        # Helper reserves by clan and no longer echoes players, so the districts must identify the job.
        self.document.update(state="UNCERTAIN", districts=list(FINAL_DISTRICTS[:3]))
        other = helper_result({}, [])
        other["challenges"] = {key: {code: challenge() for code in CODES[3:]} for key in ("player_1", "player_2")}
        existing = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": other,
        })
        client = MagicMock(create=AsyncMock(return_value=HelperJobCreateRejected(
            error=f"reserved_by_sequential_job:{JOB_ID}")), read=AsyncMock(return_value=existing))
        with (
            patch.object(service, "helper_client", return_value=client),
            patch.object(service, "choose", new=AsyncMock(return_value=MagicMock(custom_id="seq_adopt"))),
        ):
            await service.adopt_uncertain(MagicMock(), self.ctx, as_run(self.document))
        self.assertNotEqual(self.document["job_id"], JOB_ID)
        self.assertNotEqual(self.document["state"], "ACTIVE")

    async def test_uncertain_run_does_not_adopt_an_older_job_with_the_same_districts(self) -> None:
        # A full Final run always has the same seven districts, so only the creation time rules out an old job.
        self.document.update(state="UNCERTAIN", created_at=10_000.0)
        existing = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 5_000,
            "started_at": 5_001, "finished_at": None, "error": None, "result": helper_result({}, []),
        })
        client = MagicMock(create=AsyncMock(return_value=HelperJobCreateRejected(
            error=f"reserved_by_sequential_job:{JOB_ID}")), read=AsyncMock(return_value=existing))
        with (
            patch.object(service, "helper_client", return_value=client),
            patch.object(service, "choose", new=AsyncMock(return_value=MagicMock(custom_id="seq_adopt"))),
        ):
            await service.adopt_uncertain(MagicMock(), self.ctx, as_run(self.document))
        self.assertNotEqual(self.document["job_id"], JOB_ID)
        self.assertNotEqual(self.document["state"], "ACTIVE")

    async def test_uncertain_replay_keeps_its_state_when_helper_reports_a_conflicting_job(self) -> None:
        self.document.update(state="UNCERTAIN", replay_baseline={"Barbarian Camp": ["2.70", "1.40"]})
        helper = MagicMock(create=AsyncMock(return_value=HelperJobCreateRejected(
            error=f"reserved_by_sequential_job:{JOB_ID}")), read=AsyncMock())
        with (
            patch.object(service, "choose", new=AsyncMock(return_value=MagicMock(custom_id="seq_adopt"))),
            patch.object(service, "validate_replay_retry", new_callable=AsyncMock),
            patch.object(service, "helper_client", return_value=helper),
        ):
            await service.adopt_uncertain(MagicMock(), self.ctx, as_run(self.document))
        helper.create.assert_awaited_once()
        helper.read.assert_not_awaited()
        self.watch.assert_not_called()
        self.assertEqual(self.document["state"], "UNCERTAIN")
        self.assertIn("Wait for it to finish", self.ctx.send.await_args.args[0])

    async def test_cancel_always_asks_for_confirmation(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, snapshot=None)
        client = MagicMock(cancel=AsyncMock())
        ctx = MagicMock(author=MagicMock(id=7), send=AsyncMock(return_value=MagicMock(id=56)))
        back = MagicMock(custom_id="seq_cancel_back", edit_origin=AsyncMock())
        bot = MagicMock(wait_for_component=AsyncMock(return_value=MagicMock(ctx=back)))
        with patch.object(service, "helper_client", return_value=client):
            await service.cancel_run(bot, ctx, self.document["_id"])
        prompt = ctx.send.await_args.kwargs
        self.assertTrue(prompt["ephemeral"])
        self.assertEqual([(button["label"], button["custom_id"])
                          for button in prompt["components"].to_dict()["components"]],
                         [("Cancel", "seq_cancel_confirm"), ("Back", "seq_cancel_back")])
        back.edit_origin.assert_awaited_once_with(components=[])
        client.cancel.assert_not_awaited()

    async def test_expired_cancel_prompt_says_nothing_changed(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, snapshot=None)
        client = MagicMock(cancel=AsyncMock())
        prompt = MagicMock(id=56)
        ctx = MagicMock(author=MagicMock(id=7), send=AsyncMock(return_value=prompt), edit=AsyncMock())
        bot = MagicMock(wait_for_component=AsyncMock(side_effect=TimeoutError))
        with patch.object(service, "helper_client", return_value=client):
            await service.cancel_run(bot, ctx, self.document["_id"])
        ctx.edit.assert_awaited_once_with(
            prompt, content=f"{service.ERROR_EMOJI} Confirmation expired. Nothing changed.", components=[])
        client.cancel.assert_not_awaited()

    async def test_continue_after_rollback_explains_how_to_start_again(self) -> None:
        self.document.update(state="TERMINAL", open=False, job_status="cancelled", job_id=JOB_ID)
        match = MagicMock(host_clans=[None, None], participants=[MagicMock(result=[None] * 7)] * 2)
        for side, paused, command in (
            (LIVE_SIDE, [], "Start it again with `/match autostart`."),
            (LIVE_SIDE, [0, 1], "Start it again with `/match autostart`."),
            (1, [], "Start it again with `/match autostart` with `player`."),
            (1, [1], "Start it again with `/match autostart` with `player`."),
        ):
            with self.subTest(side=side, paused=paused):
                run = as_run({**self.document, "side": side})
                match.final_scouting_paused_sides = paused
                with (
                    patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
                    patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
                    patch.object(service, "latest_run", new=AsyncMock(return_value=run)),
                    patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
                ):
                    await service.continue_run(MagicMock(), self.ctx, run)
                launch.assert_not_awaited()
                reply = self.ctx.send.await_args.args[0]
                self.assertIn("was aborted" if paused else "has no active host", reply)
                self.assertIn(command, reply)
                self.assertNotIn("#CLAN", reply)
                self.assertEqual(service.progress_components(run, match), [])

    async def test_continue_after_a_clan_change_displays_the_clan_names(self) -> None:
        self.document.update(state="TERMINAL", open=False, job_status="cancelled", job_id=JOB_ID)
        run = as_run(self.document)
        match = MagicMock(host_clans=["#NEW", None], participants=[MagicMock(result=[None] * 7)] * 2)
        clans = MagicMock(to_list=AsyncMock(return_value=[
            SimpleNamespace(tag="#CLAN", name="Lantern Clan"), SimpleNamespace(tag="#NEW", name="Maple Clan"),
        ]))
        with (
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
            patch.object(service, "latest_run", new=AsyncMock(return_value=run)),
            patch.object(service.resources.Clan, "find", return_value=clans),
            patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
        ):
            await service.continue_run(MagicMock(), self.ctx, run)
        launch.assert_not_awaited()
        reply = self.ctx.send.await_args.args[0]
        self.assertIn("**Lantern Clan**", reply)
        self.assertIn("**Maple Clan**", reply)
        self.assertNotIn("#CLAN", reply)
        self.assertNotIn("#NEW", reply)

    async def test_continue_in_the_same_clan_uses_the_existing_match_start(self) -> None:
        self.document.update(state="TERMINAL", open=False, job_status="cancelled", job_id=JOB_ID, start_message_id=55)
        run = as_run(self.document)
        match = MagicMock(host_clans=["#CLAN", None], old_msgs=[55, None],
                          participants=[MagicMock(result=[None] * 7)] * 2)
        with (
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
            patch.object(service, "latest_run", new=AsyncMock(return_value=run)),
            patch.object(service, "match_runs", new=AsyncMock(return_value=[run])),
            patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
        ):
            await service.continue_run(MagicMock(), self.ctx, run)
        self.assertEqual(launch.await_args.args[2].start_message_id, 55)
        self.assertEqual(launch.await_args.args[2].previous_run_id, run.id)
        self.assertEqual(service.progress_components(run, match)[0].components[0].label, "Continue")

    async def test_continue_picker_can_skip_districts_and_resume_them_from_the_original_layouts(self) -> None:
        self.document.update(state="TERMINAL", open=False, snapshot=helper_result({
            "player_1": ["BC"], "player_2": ["BC"],
        }, []))
        original = as_run(self.document)
        match = MagicMock(host_clans=["#CLAN", None], participants=[MagicMock(result=[None] * 7)] * 2)
        ctx = MagicMock(author=MagicMock(id=7), defer=AsyncMock(), send=AsyncMock(),
                        custom_id=f"helper_seq_continue|{original.id}")
        selected = SimpleNamespace(author=ctx.author, values=["Dragon Cliffs"], defer=AsyncMock(), edit_origin=AsyncMock(),
                                   custom_id="seq_continue_district")
        confirm = SimpleNamespace(defer=AsyncMock(), edit_origin=AsyncMock(), custom_id="seq_continue_confirm")

        async def select_and_confirm(*, check, **_):
            check(SimpleNamespace(ctx=selected))
            return SimpleNamespace(ctx=confirm)

        bot = MagicMock(wait_for_component=AsyncMock(side_effect=select_and_confirm))
        cog = MatchCommands(bot)
        with (
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
            patch.object(service, "latest_run", new=AsyncMock(side_effect=lambda *_: as_run(self.document))),
            patch.object(service, "match_runs", new=AsyncMock(side_effect=lambda *_: [original, as_run(self.document)])),
            patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
        ):
            await cog.helper_sequential_continue.callback.func(cog, ctx)
            prompt = ctx.send.await_args.kwargs
            self.assertTrue(prompt["ephemeral"])
            options = prompt["components"][0].to_dict()["components"][0]["options"]
            self.assertEqual([option["value"] for option in options if option["default"]], ["Balloon Lagoon"])
            selected.edit_origin.assert_awaited_once()
            confirm.edit_origin.assert_awaited_once_with(components=[])
            first = launch.await_args.args[2]
            self.assertEqual(first.districts, list(FINAL_DISTRICTS[3:]))
            self.assertEqual(first.request.payload.base_links_for_player_1, LINKS[3:])

            completed = ["DC", "GQ", "SP", "GM"]
            self.document.update(_id=PydanticObjectId(), previous_run_id=original.id, districts=first.districts,
                                 create_request=first.request.model_dump(by_alias=True, exclude_none=True),
                                 snapshot=helper_result({"player_1": completed, "player_2": completed}, []))
            bot.wait_for_component.side_effect = None
            bot.wait_for_component.return_value = SimpleNamespace(ctx=confirm)
            ctx.custom_id = f"helper_seq_continue|{self.document['_id']}"
            await cog.helper_sequential_continue.callback.func(cog, ctx)
            second = launch.await_args.args[2]
            self.assertEqual(second.districts, ["Balloon Lagoon", "Builder's Workshop"])
            self.assertEqual(second.request.payload.base_links_for_player_1, LINKS[1:3])
            self.assertEqual(second.request.payload.base_links_for_player_2, LINKS[1:3])

    async def test_continue_confirmation_rechecks_a_district_that_was_scored_while_the_picker_was_open(self) -> None:
        self.document.update(state="TERMINAL", open=False)
        run = as_run(self.document)
        match = MagicMock(host_clans=["#CLAN", None], participants=[
            MagicMock(result=[None] * 7), MagicMock(result=[None] * 7),
        ])
        ctx = MagicMock(author=MagicMock(id=7), defer=AsyncMock(), send=AsyncMock())

        async def confirm(**_):
            match.participants[0].result[0] = "3.100"
            match.participants[1].result[0] = "2.85"
            return SimpleNamespace(ctx=SimpleNamespace(defer=AsyncMock(), edit_origin=AsyncMock()))

        bot = MagicMock(wait_for_component=AsyncMock(side_effect=confirm))
        with (
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
            patch.object(service, "latest_run", new=AsyncMock(return_value=run)),
            patch.object(service, "match_runs", new=AsyncMock(return_value=[run])),
            patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
        ):
            await service.continue_from_button(bot, ctx, run.id)
        launch.assert_not_awaited()
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertIn("no longer pending", ctx.send.await_args.args[0])
        self.assertEqual([participant.result[0] for participant in match.participants], ["3.100", "2.85"])

    async def test_picker_acknowledges_new_choices_and_confirmation_during_a_slow_edit(self) -> None:
        bot = ipy.Client()
        registered, editing, next_choice, confirmed, release_edit = (anyio.Event() for _ in range(5))
        author = SimpleNamespace(id=7)
        ctx = SimpleNamespace(author=author, send=AsyncMock(return_value=SimpleNamespace(id=55)))
        received = []
        wait_for = bot.wait_for

        def register(*args, **kwargs):
            wait = wait_for(*args, **kwargs)
            registered.set()
            return wait

        async def edit_selection(**kwargs):
            editing.set()
            await release_edit.wait()

        async def acknowledge_choice(**kwargs):
            next_choice.set()

        async def acknowledge_confirm(**kwargs):
            confirmed.set()

        selected = SimpleNamespace(author=author, message_id=55, custom_id="seq_continue_district",
                                   values=["Dragon Cliffs"], defer=AsyncMock(), edit_origin=edit_selection)
        next_selected = SimpleNamespace(author=author, message_id=55, custom_id="seq_continue_district",
                                        values=["Golem Quarry"], defer=acknowledge_choice, edit_origin=AsyncMock())
        confirm = SimpleNamespace(author=author, message_id=55, custom_id="seq_continue_confirm",
                                  defer=acknowledge_confirm, edit_origin=AsyncMock())

        async def pick():
            received.append(await service._pick_start_district(bot, ctx, list(FINAL_DISTRICTS)))

        with patch.object(bot, "wait_for", side_effect=register), anyio.fail_after(2):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(pick)
                await registered.wait()
                bot.dispatch(ipy.events.Component(ctx=selected))
                await editing.wait()
                bot.dispatch(ipy.events.Component(ctx=next_selected))
                bot.dispatch(ipy.events.Component(ctx=confirm))
                await next_choice.wait()
                await confirmed.wait()
                release_edit.set()

        self.assertEqual(received, ["Golem Quarry"])
        next_selected.edit_origin.assert_awaited_once()
        confirm.edit_origin.assert_awaited_once_with(components=[])

    async def test_cancel_finishes_rollback_before_a_pending_continue_can_relaunch(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, start_message_id=55,
                             progress_channel_id=55, progress_message_id=56)
        match = MagicMock(host_clans=["#CLAN", None], participants=[MagicMock(result=[None] * 7)] * 2)
        cancelled = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "cancelled", "created_at": 1,
            "started_at": 2, "finished_at": 3, "error": None, "result": None,
        })
        client = MagicMock(cancel=AsyncMock(), read=AsyncMock(return_value=cancelled))
        bot = MagicMock()
        continue_ctx = MagicMock(author=MagicMock(id=7), defer=AsyncMock(), send=AsyncMock())
        rolling_back = anyio.Event()
        continue_clicked = anyio.Event()
        allow_rollback = anyio.Event()

        async def rollback(_ctx, _run, *, retryable=False):
            rolling_back.set()
            await allow_rollback.wait()
            match.host_clans[0] = None
            return "\n\nMatch aborted."

        async def press_continue():
            continue_clicked.set()
            await service.continue_from_button(bot, continue_ctx, self.document["_id"])

        self.rollback.side_effect = rollback
        with (
            patch.object(service, "choose", new=AsyncMock(return_value=MagicMock(custom_id="seq_cancel_confirm", edit=AsyncMock()))),
            patch.object(service, "helper_client", return_value=client),
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
            patch.object(service, "latest_run", new=AsyncMock(side_effect=lambda *_: as_run(self.document))),
            patch.object(service, "match_runs", new=AsyncMock(return_value=[as_run(self.document)])),
            patch.object(service, "finish_stored_sides", new_callable=AsyncMock),
            patch.object(service, "progress_message", new=AsyncMock(return_value=MagicMock())),
            patch.object(service, "edit_channel_message", new_callable=AsyncMock) as edit,
            patch.object(service, "launch_run", new_callable=AsyncMock) as launch,
            anyio.fail_after(3),
        ):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(service.cancel_run, bot, self.ctx, self.document["_id"])
                await rolling_back.wait()
                tasks.start_soon(press_continue)
                await continue_clicked.wait()
                allow_rollback.set()
        self.assertEqual(self.document["state"], "TERMINAL")
        self.assertIsNone(match.host_clans[0])
        launch.assert_not_awaited()
        edit.assert_awaited_once()
        self.assertEqual(edit.await_args.kwargs["components"], [])
        self.assertIn("/match autostart", continue_ctx.send.await_args.args[0])

    async def apply(self, outcome, stale: str | None = None) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID)
        with patch.object(service, "store_verified_scores", new=AsyncMock(return_value=["Barbarian Camp P1 3.100"])) \
                as store, patch.object(service, "finish_stored_sides", new=AsyncMock()) as finish:
            await service.apply_read(MagicMock(), as_run(self.document), MagicMock(), outcome, stale)
        self.store, self.finish = store, finish

    async def test_terminal_job_stores_scores_before_closing(self) -> None:
        job = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match_on_stored", "status": "succeeded", "created_at": 1,
            "started_at": 2, "finished_at": 3, "error": None,
            "result": helper_result({"player_1": CODES, "player_2": CODES}, [verified("BC", "player_1")]),
        })
        await self.apply(job)
        self.store.assert_awaited_once()
        self.finish.assert_awaited_once()
        self.assertFalse(self.document["open"])
        self.assertEqual(self.document["job_status"], "succeeded")
        self.assertIn("district_played", [event["kind"] for event in self.document["events"]])

    async def test_terminal_cleanup_survives_database_outage_and_retries_with_fresh_state(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID)
        job = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "succeeded", "created_at": 1,
            "started_at": 2, "finished_at": 3, "error": None, "result": None,
        })
        bot = MagicMock()
        with patch.object(service, "finish_stored_sides", new=AsyncMock(side_effect=[
            AutoReconnect("outage"), None,
        ])) as finish:
            with self.assertRaises(AutoReconnect):
                await service.apply_read(bot, as_run(self.document), MagicMock(), job, None)
            self.assertEqual(self.document["state"], "TERMINAL")
            self.assertEqual(self.document["terminal_cleanup"], "finish")
            await service.sync_run(bot, self.document["_id"])
            await service.sync_run(bot, self.document["_id"])
        self.assertEqual(finish.await_count, 2)
        self.assertIsNone(self.document["terminal_cleanup"])
        # Each check of a live run also refreshes its Final-channel scoreboard.
        self.scoreboard.assert_awaited_with(bot, MATCH_ID)

    async def test_delayed_cancel_restores_first_start_once_after_retry(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, start_message_id=55)
        running = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": None,
        })
        cancelled = running.model_copy(update={"status": "cancelled", "finished_at": 3})
        helper = MagicMock(read=AsyncMock(side_effect=[running, running, cancelled]), cancel=AsyncMock())
        bot = MagicMock(cache=MagicMock(fetch_channel=AsyncMock(return_value=self.ctx.channel)))
        cancel = MagicMock(custom_id="seq_cancel_confirm", edit=AsyncMock())
        with (
            patch.object(service, "choose", new=AsyncMock(return_value=cancel)),
            patch.object(service, "helper_client", return_value=helper),
            patch.object(service.Match, "get", new=AsyncMock(return_value=MagicMock())),
            patch.object(service, "stale_reason", new=AsyncMock(return_value=None)),
        ):
            await service.cancel_run(bot, self.ctx, self.document["_id"])
            self.assertTrue(self.document["open"])
            self.assertEqual(self.document["cancel_requested_by"], "7")
            # The outcome replaces the confirmation prompt's question.
            self.assertEqual(cancel.edit.await_args.args[0], "@original")
            self.assertIn("has not stopped", cancel.edit.await_args.kwargs["content"])
            self.rollback.assert_not_awaited()
            await service.sync_run(bot, self.document["_id"])
            await service.sync_run(bot, self.document["_id"])
        self.rollback.assert_awaited_once()
        self.assertIsNone(self.document["terminal_cleanup"])

    async def test_unconfirmed_thread_or_rollback_error_keeps_effect_pending(self) -> None:
        self.document.update(state="TERMINAL", open=False, terminal_cleanup="rollback", cancel_requested_by="7")
        fetch = AsyncMock(side_effect=[None, self.ctx.channel, self.ctx.channel])
        bot = MagicMock(cache=MagicMock(fetch_channel=fetch))
        self.rollback.side_effect = [service.TerminalCleanupPending("CAS failed"), None]
        for _ in range(2):
            with self.assertRaises(service.TerminalCleanupPending):
                await service.sync_run(bot, self.document["_id"])
            self.assertEqual(self.document["terminal_cleanup"], "rollback")
        await service.sync_run(bot, self.document["_id"])
        self.assertIsNone(self.document["terminal_cleanup"])
        self.assertEqual(self.rollback.await_count, 2)

    async def test_cleanup_failing_past_its_window_stops_blocking_and_reports(self) -> None:
        # A pending cleanup blocks the clan, new runs and Final result entry, so it must not retry forever.
        self.document.update(state="TERMINAL", open=False, terminal_cleanup="rollback", cancel_requested_by="7",
                             terminal_cleanup_until=time.time() + 60)
        bot = MagicMock(cache=MagicMock(fetch_channel=AsyncMock(return_value=self.ctx.channel)))
        self.rollback.side_effect = service.TerminalCleanupPending("CAS failed")
        with self.assertRaises(service.TerminalCleanupPending):
            await service.sync_run(bot, self.document["_id"])
        self.assertEqual(self.document["terminal_cleanup"], "rollback")

        self.document["terminal_cleanup_until"] = time.time() - 1
        with self.assertLogs(level="ERROR"):
            await service.sync_run(bot, self.document["_id"])
        self.assertIsNone(self.document["terminal_cleanup"])
        self.assertEqual(self.document["close_reason"], service.CLEANUP_ABANDONED_REASON)
        self.assertEqual(self.document["events"][-1]["kind"], "cleanup_abandoned")

    async def test_cancel_after_a_posted_challenge_never_rolls_back(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, start_message_id=55, cancel_requested_by="7")
        cancelled = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "cancelled", "created_at": 1,
            "started_at": 2, "finished_at": 3, "error": None, "result": helper_result({}, []),
        })
        with (
            patch.object(service, "store_verified_scores", new=AsyncMock(return_value=[])),
            patch.object(service, "finish_stored_sides", new=AsyncMock()) as finish,
        ):
            await service.apply_read(MagicMock(), as_run(self.document), MagicMock(), cancelled, None)
        self.rollback.assert_not_awaited()
        finish.assert_awaited_once()
        self.assertEqual(self.document["job_status"], "cancelled")
        self.assertIsNone(self.document["terminal_cleanup"])

    async def test_tracking_failure_keeps_the_run_open_and_counts_failures(self) -> None:
        await self.apply(HelperTrackingFailure(job_id=JOB_ID, reason="Helper could not be reached."))
        await self.apply(HelperTrackingFailure(job_id=JOB_ID, reason="Helper could not be reached."))
        self.assertTrue(self.document["open"])
        self.assertEqual(self.document["poll_failures"], 2)
        self.assertEqual([event["kind"] for event in self.document["events"]], ["poll_failed"])
        description = ui.progress_embed(as_run(self.document), None).description
        self.assertIn("Helper status unavailable", description)
        self.assertIn("since <t:", description)

    async def test_cancelled_final_cancels_helper_and_closes_without_finalizing_scores(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID, final_id=str(PydanticObjectId()))
        source = MagicMock(final_superseded=True, final_contestant_revision=1, final_attempt=1,
                           final_result_id=None)
        running = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": None,
        })
        cancelled = running.model_copy(update={"status": "cancelled", "finished_at": 3})
        client = MagicMock(read=AsyncMock(side_effect=[running, cancelled]), cancel=AsyncMock())
        with patch.object(service.Match, "get", new=AsyncMock(return_value=source)), \
                patch.object(service.EloFinal, "find_one", new=AsyncMock(return_value=MagicMock(state="CANCELLED"))), \
                patch.object(service, "helper_client", return_value=client), \
                patch.object(service, "refresh_progress", new=AsyncMock()), \
                patch.object(service, "store_verified_scores", new=AsyncMock()) as store, \
                patch.object(service, "finish_stored_sides", new=AsyncMock()) as finish:
            closed = await service.sync_run(MagicMock(), self.document["_id"])
        client.cancel.assert_awaited_once()
        self.assertEqual(client.cancel.await_args.args[1], JOB_ID)
        self.assertFalse(closed.open)
        self.assertEqual(closed.state, "TERMINAL")
        self.assertEqual(closed.job_status, "cancelled")
        self.assertEqual(closed.close_reason, "The Final was cancelled.")
        store.assert_not_awaited()
        finish.assert_not_awaited()

    async def test_thread_deletion_discards_lost_create_ack_without_contacting_helper(self) -> None:
        # Nobody can adopt the job once its thread is gone; leaving the run open would block its clan forever.
        self.document.update(state="UNCERTAIN", job_id=None)
        query = MagicMock(to_list=AsyncMock(return_value=[as_run(self.document)]))
        with (
            patch.object(HelperSequentialRun, "find", return_value=query),
            patch.object(service, "helper_client") as client,
            self.assertLogs(level="WARNING"),
        ):
            self.assertTrue(await service.close_runs_for_thread("55"))
        self.assertFalse(self.document["open"])
        self.assertIn("Helper may still be hosting", self.document["close_reason"])
        client.assert_not_called()

    async def test_thread_deletion_retries_remote_job_and_respects_close_cas(self) -> None:
        self.document.update(state="ACTIVE", job_id=JOB_ID)
        query = MagicMock(to_list=AsyncMock(return_value=[as_run(self.document)]))
        running = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": None,
        })
        cancelled = running.model_copy(update={"status": "cancelled", "finished_at": 3})
        helper = MagicMock(cancel=AsyncMock(), read=AsyncMock(side_effect=[running, running, cancelled, cancelled]))
        with (
            patch.object(HelperSequentialRun, "find", return_value=query),
            patch.object(service, "helper_client", return_value=helper),
        ):
            self.assertFalse(await service.close_runs_for_thread("55"))
            self.assertTrue(self.document["open"])
            with patch.object(service, "close_run", new=AsyncMock(return_value=False)):
                self.assertFalse(await service.close_runs_for_thread("55"))
            self.assertTrue(self.document["open"])
            self.assertTrue(await service.close_runs_for_thread("55"))
        self.assertFalse(self.document["open"])
        helper.cancel.assert_awaited_once()

    async def test_stale_run_stays_open_while_helper_is_still_hosting(self) -> None:
        running = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None, "result": None,
        })
        await self.apply(running, stale="The Final result was submitted.")
        self.assertTrue(self.document["open"])
        self.store.assert_not_awaited()


class TestStatus(unittest.TestCase):
    def test_progress_distinguishes_sent_attacked_and_durably_stored_districts(self) -> None:
        snapshot = helper_result(
            {"player_1": ["BC", "BW"], "player_2": ["BC", "BW"]},
            [verified("BW", "player_1"), verified("BW", "player_2")],
        )
        snapshot["active_districts"] = {"player_1": "BW", "player_2": "BW"}
        for challenges in snapshot["challenges"].values():
            for code in CODES[3:]:
                challenges[code] = challenge(posted=False)
        match = MagicMock(participants=[
            MagicMock(result=["3.100", None, "3.100", None, None, None, None]),
            MagicMock(result=["2.85", None, None, None, None, None, None]),
        ])
        run = as_run(run_document(snapshot=snapshot, last_polled_at=1))
        description = ui.progress_embed(run, match).to_dict()["description"]
        self.assertIn("**Reading scores**", description)
        rows = description.splitlines()
        self.assertTrue(any(line.startswith(str(ui.SUCCESS_EMOJI)) and "Barbarian Camp" in line
                            and "Scores stored" in line and "85%" in line for line in rows))
        self.assertTrue(any("Balloon Lagoon" in line and "Challenge sent" in line for line in rows))
        workshop = next(line for line in rows if "Builder's Workshop" in line)
        self.assertIn("Attacked", workshop)
        self.assertIn("Scores pending", workshop)
        self.assertNotIn(str(ui.SUCCESS_EMOJI), workshop)
        self.assertIn("➖ Dragon Cliffs", rows)

    def test_terminal_progress_marks_attacked_district_with_no_score_for_review(self) -> None:
        snapshot = helper_result({"player_1": ["BC"]}, [], ("player_1",))
        run = as_run(run_document(snapshot=snapshot, side=1, state="TERMINAL", open=False,
                                  close_reason="Helper job failed.", districts=["Barbarian Camp"]))
        match = MagicMock(participants=[
            MagicMock(result=["3.100"] + [None] * 6),
            MagicMock(result=[None] * 7),
        ])
        description = ui.progress_embed(run, match).to_dict()["description"]
        self.assertIn("Helper job failed.", description)
        self.assertIn("Attacked", description)
        self.assertIn("Scores missing", description)
        self.assertNotIn(str(ui.SUCCESS_EMOJI), description)
        match.participants[1].result[0] = "2.85"
        description = ui.progress_embed(run, match).to_dict()["description"]
        self.assertIn("Scores stored · `2⭐ 85%`", description)
        self.assertIn(str(ui.SUCCESS_EMOJI), description)

    def test_live_change_with_same_status_and_count_is_flagged(self) -> None:
        saved = helper_result({}, [])
        fresh = deepcopy(saved)
        for challenges in saved["challenges"].values():
            challenges["BC"]["posted_at"] = None
        run = as_run(run_document(snapshot=saved, job_status="running", error=None))
        live = HelperSequentialJob.model_validate({
            "id": JOB_ID, "type": "host_sequential_live_match", "status": "running", "created_at": 1,
            "started_at": 2, "finished_at": None, "error": None,
            "result": fresh,
        })
        embed = ui.status_embed(run, None, [], live, None, "Lantern Clan")
        live_field = next(field for field in embed.fields if field.name == "**Helper (live)**")
        self.assertIn("Differs from the saved state", live_field.value)
        overview = next(field.value for field in embed.fields if field.name == "**Run**")
        self.assertIn("Lantern Clan", overview)
        self.assertNotIn("#CLAN", overview)
        districts = next(field.value for field in embed.fields if field.name == "**Districts**")
        self.assertIn(f"{ui.CLASHING_SWORD_EMOJI} **Barbarian Camp** · Challenge sent", districts)


class TestRunList(unittest.IsolatedAsyncioTestCase):
    async def page(self, page: int, count: int = 23):
        documents = [as_run(run_document(final_node_id=f"N{index}")) for index in range(count)]
        cursor = MagicMock()
        cursor.sort.return_value.to_list = AsyncMock(return_value=documents)
        clans = MagicMock(to_list=AsyncMock(return_value=[SimpleNamespace(tag="#CLAN", name="Lantern Clan")]))
        with (
            patch.object(HelperSequentialRun, "find", return_value=cursor),
            patch.object(service.resources.Clan, "find", return_value=clans),
            patch.object(service.chat_reset, "list_resets", new=AsyncMock(return_value=[])),
        ):
            return await service.list_page("all", "#CLAN", page)

    async def test_pages_cover_every_run_and_disable_arrows_at_the_ends(self) -> None:
        cases = {0: ("N0", True, False, "1/3"), 1: ("N10", False, False, "2/3"), 2: ("N20", False, True, "3/3"),
                 9: ("N20", False, True, "3/3")}
        for page, (first, left_off, right_off, label) in cases.items():
            with self.subTest(page=page):
                embed, components, total = await self.page(page)
                left, number, right = components[0].components
                self.assertEqual(total, 3)
                self.assertIn(f"**{first}**", embed.description.splitlines()[0])
                self.assertIn("**Lantern Clan**", embed.description)
                self.assertNotIn("#CLAN", embed.description)
                self.assertEqual((left.disabled, right.disabled, number.label), (left_off, right_off, label))
                self.assertTrue(right.custom_id.endswith("|all|#CLAN"))

    async def test_other_users_and_invalid_jumps_do_not_change_the_page(self) -> None:
        cog = MatchCommands(MagicMock())
        message = MagicMock(interaction=MagicMock(user=MagicMock(id=7)))
        stranger = MagicMock(author=MagicMock(id=8), message=message, custom_id="helper_runs_right|1|all|#CLAN",
                             send=AsyncMock(), edit_origin=AsyncMock())
        await cog.helper_runs_arrow.callback.func(cog, stranger)
        stranger.edit_origin.assert_not_awaited()
        self.assertIn("another user's components", stranger.send.await_args.args[0])

        owner = MagicMock(author=MagicMock(id=7), message=message, custom_id="helper_runs_jump|all|#CLAN",
                          send=AsyncMock(), edit=AsyncMock(), defer=AsyncMock())
        runs = [as_run(run_document(final_node_id=f"N{index}")) for index in range(23)]
        cursor = MagicMock()
        cursor.sort.return_value.to_list = AsyncMock(return_value=runs)
        with (
            patch.object(HelperSequentialRun, "find", return_value=cursor),
            patch.object(service.chat_reset, "list_resets", new=AsyncMock(return_value=[])),
        ):
            await cog.helper_runs_jump.callback.func(cog, owner, page="9")
        owner.edit.assert_not_awaited()
        self.assertIn("between 1 and 3", owner.send.await_args.args[0])

    async def test_single_page_enables_jump_only_when_there_are_runs(self) -> None:
        for count in (0, 1):
            with self.subTest(count=count):
                _, components, total = await self.page(0, count=count)
                left, number, right = components[0].components
                self.assertEqual((total, left.disabled, right.disabled, number.label), (1, True, True, "1/1"))
                self.assertEqual(number.disabled, count == 0)


class TestGuardAndForm(unittest.IsolatedAsyncioTestCase):
    async def test_store_result_button_is_refused_while_a_run_is_open(self) -> None:
        cog = MatchCommands(MagicMock())
        match = MagicMock(format="elo_final_seven", final_districts=list(FINAL_DISTRICTS), is_war=True)
        ctx = MagicMock(custom_id="match_result_store|T|0", send=AsyncMock(), send_modal=AsyncMock())
        with patch("elo_bot.extensions.match.result_store.Match") as model, \
                patch("elo_bot.extensions.match.result_store.result_input_error", return_value=None), \
                patch("elo_bot.extensions.match.result_store.require_source_result_role", new=AsyncMock()), \
                patch("elo_bot.extensions.match.result_store.check_match_control", new=AsyncMock(return_value=True)), \
                patch("elo_bot.extensions.match.result_store.open_run_refusal",
                      new=AsyncMock(return_value="Helper is running a sequential match here.")):
            model.find_one = AsyncMock(return_value=match)
            await cog.result_store_button.callback.func(cog, ctx)
        ctx.send_modal.assert_not_awaited()
        self.assertEqual(ctx.send.await_args.args[0], f"{ERROR_EMOJI} Helper is running a sequential match here.")

    async def test_guard_only_queries_final_matches(self) -> None:
        with patch.object(runs, "open_runs", new=AsyncMock(return_value=[MagicMock()])) as open_runs:
            self.assertIsNone(await runs.open_run_refusal(MagicMock(format="ordinary_three", token="T"), 0))
            open_runs.assert_not_awaited()
            refusal = await runs.open_run_refusal(MagicMock(format="elo_final_seven", token="T"), 0)
        self.assertIn("/match helper recover", refusal)
        open_runs.assert_awaited_once_with("T", 0)

    async def test_result_form_prefills_missing_scores_without_moving_saved_districts(self) -> None:
        node = MagicMock(id="QF1", contestants=["1", "2"], result_id=None,
                         result_version=0, contestant_revision=1, attempt=1)
        final = MagicMock(season_number=3, player_nicknames={"1": "Alpha", "2": "Beta"}, nodes={"QF1": node})
        stored = ["3.100", None, "2.85", "", "1.44", None, "3.100"]
        source = MagicMock(final_node_id="QF1", participants=[
            MagicMock(user_id="1", result=stored.copy()), MagicMock(user_id="2", result=[None] * 7),
        ])
        ctx = MagicMock(author=MagicMock(id=9), send_modal=AsyncMock())
        with patch.object(result_ui, "require_source_result_role", new=AsyncMock(return_value=final)):
            await result_ui.show_source_result_form(ctx, source)
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual([component.value.splitlines() for component in modal.components[:2]], [
            ["3.100", "0.00", "2.85", "0.00", "1.44", "0.00", "3.100"], ["0.00"] * 7,
        ])
        self.assertEqual(source.participants[0].result, stored)
        self.assertEqual(source.participants[1].result, [None] * 7)


class TestProgressRefresh(unittest.IsolatedAsyncioTestCase):
    async def test_polls_that_only_change_the_check_time_do_not_edit_the_progress_message(self) -> None:
        service._PROGRESS_SHOWN.clear()
        document = run_document(progress_channel_id=55, progress_message_id=56, snapshot=helper_result({}, []))
        match = Match.model_construct(host_clans=["#CLAN", None], final_replay_run_id=None, final_result_id=None,
                                      participants=[Participant.model_construct(result=[None] * 7)] * 2)
        with (
            patch.object(service.Match, "get", new=AsyncMock(return_value=match)),
            patch.object(service, "progress_message", new=AsyncMock(return_value=MagicMock())),
            patch.object(service, "edit_channel_message", new_callable=AsyncMock) as edit,
        ):
            for polled_at in (100.0, 105.0, 110.0):
                await service.refresh_progress(MagicMock(), as_run({**document, "last_polled_at": polled_at}))
            self.assertEqual(edit.await_count, 1)

            played = helper_result({"player_1": ["BC"], "player_2": ["BC"]}, [])
            await service.refresh_progress(MagicMock(), as_run({**document, "last_polled_at": 115.0, "snapshot": played}))
        self.assertEqual(edit.await_count, 2)
        self.assertIn("updated <t:115:R>", edit.await_args.kwargs["embed"].description)


class TestReplayPermission(unittest.IsolatedAsyncioTestCase):
    async def test_helpers_reach_the_replay_and_players_are_refused(self) -> None:
        for roles, is_refused in (({STAFF_ROLE}, False), ({PLAYER_ROLE}, True)):
            with self.subTest(roles=roles):
                ctx = MagicMock(defer=AsyncMock(), send=AsyncMock(), channel_id=55, message_id=56)
                ctx.author.has_role.side_effect = lambda role, roles=roles: role in roles
                with patch.object(service.HelperSequentialRun, "get", new=AsyncMock(return_value=None)) as get:
                    await service.replay_from_button(MagicMock(), ctx, PydanticObjectId())
                message = ctx.send.await_args.args[0]
                if is_refused:
                    get.assert_not_awaited()
                    self.assertIn("Only helpers can replay districts.", message)
                else:
                    # Past the role check, a missing run gets the ordinary stale-control answer.
                    get.assert_awaited_once()
                    self.assertIn("current Helper progress message", message)
