import asyncio
import io
import json
import os
import unittest
from copy import deepcopy
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import interactions as ipy
from beanie import PydanticObjectId
from beanie.odm.fields import ExpressionField
from beanie.odm.settings.document import DocumentSettings
from bson import DBRef
from pymongo.errors import OperationFailure
from pymongo.results import DeleteResult, UpdateResult

from elo_bot.extensions import data as data_commands
from elo_bot.integrations import files as file_helpers
from tests import _data_reset_fixture as reset_fixture
from elo_bot.config.game import BASE_STORE_SLOTS
from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.db import Match, MatchPlayerStats, Player, RecordedMatch


def context() -> MagicMock:
    return MagicMock(defer=AsyncMock(), send=AsyncMock())


class TestDeleteMatchConsistency(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from tests._final_empty_storage import empty_final_storage
        empty_final_storage(self)
        for model in (Player, RecordedMatch):
            self.enterContext(patch.object(model, "_document_settings", DocumentSettings(
                name=model.Settings.name, use_state_management=True,
            )))
        for model, field in ((Player, "user_id"), (RecordedMatch, "id")):
            self.enterContext(patch.object(model, field, ExpressionField(field), create=True))
        self.recorded = RecordedMatch.model_construct(id="R1", time=1, players={
            user_id: MatchPlayerStats(
                stars=9, destruction=300, opponent_stars=8, opponent_destruction=290,
                opponent=opponent, elo_change=change, won=change > 0,
            ) for user_id, opponent, change in (("111", "222", 20), ("222", "111", -20))
        })
        self.players = {
            user_id: Player.model_construct(
                id=user_id, user_id=user_id, tag="#TAG", elo=1000, highest_elo=1200,
                matches=[self.recorded.model_copy(deep=True)], wins=7,
            ) for user_id in self.recorded.players
        }
        for player in self.players.values():
            player._save_state()
        self.cog = data_commands.DataCommands(MagicMock())
        self.failure_user: str | None = None
        self.fail_delete = False
        self.events: list[str] = []

        async def find_player(query, **_kwargs) -> Player:
            return self.players[query["user_id"]].model_copy(deep=True)

        async def legacy_set(document: Player, updates, **_kwargs) -> Player:
            self.fail_if_requested(document.user_id)
            stored = self.players[document.user_id]
            for field, value in updates.items():
                setattr(stored, field, deepcopy(value))
            stored._save_state()
            self.events.append(document.user_id)
            return document

        async def conditional_update(query, updates, **_kwargs) -> UpdateResult:
            user_id = query["user_id"]
            self.fail_if_requested(user_id)
            player = self.players[user_id]
            references = [match.to_ref() for match in player.matches]
            if query.get("matches") not in references:
                return UpdateResult({"n": 0, "nModified": 0}, acknowledged=True)
            player.elo += updates["$inc"]["elo"]
            player.matches = [match for match in player.matches if match.to_ref() != updates["$pull"]["matches"]]
            player._save_state()
            self.events.append(user_id)
            return UpdateResult({"n": 1, "nModified": 1}, acknowledged=True)

        async def delete_recorded(query, **_kwargs) -> DeleteResult:
            if self.fail_delete:
                self.fail_delete = False
                raise OperationFailure("injected recorded match deletion failure")
            self.assertEqual(query, {"_id": "R1"})
            self.events.append("delete")
            return DeleteResult({"n": 1}, acknowledged=True)

        original_find = RecordedMatch.find_one

        def find_recorded(query, **kwargs):
            if query == {"_id": "R1"}:
                return original_find(query, **kwargs)
            return AsyncMock(return_value=self.recorded.model_copy(deep=True))()

        self.enterContext(patch.object(Player, "find_one", side_effect=find_player))
        self.enterContext(patch.object(Player, "set", new=legacy_set))
        self.collection = MagicMock(update_one=AsyncMock(side_effect=conditional_update))
        self.enterContext(patch.object(Player, "get_pymongo_collection", return_value=self.collection))
        self.enterContext(patch.object(RecordedMatch, "find_one", side_effect=find_recorded))
        recorded_collection = MagicMock(delete_one=AsyncMock(side_effect=delete_recorded))
        recorded_collection.name = "recorded_matches"
        self.enterContext(patch.object(RecordedMatch, "get_pymongo_collection", return_value=recorded_collection))

    def fail_if_requested(self, user_id: str) -> None:
        if user_id == self.failure_user:
            self.failure_user = None
            raise OperationFailure("injected player update failure")

    async def invoke(self, ctx: MagicMock) -> None:
        await self.cog.data_delete_match.callback.func(self.cog, ctx, "R1")

    async def test_retry_only_rolls_back_participants_with_the_match_link(self) -> None:
        # Given: Player 2 fails after Player 1's rollback commits.
        self.failure_user = "222"
        failed = context()
        with self.assertRaises(OperationFailure):
            await self.invoke(failed)
        self.assertEqual([p.elo for p in self.players.values()], [980, 1000])
        failed.send.assert_not_awaited()
        self.assertNotIn("delete", self.events)
        # When: the same deletion is retried.
        succeeded = context()
        await self.invoke(succeeded)
        # Then: each original change is reversed exactly once before deletion succeeds.
        self.assertEqual([p.elo for p in self.players.values()], [980, 1020])
        self.assertEqual(self.events, ["111", "222", "delete"])
        self.assertTrue(succeeded.send.await_args.args[0].startswith(str(SUCCESS_EMOJI)))
        self.assertEqual([p.matches for p in self.players.values()], [[], []])
        self.assertEqual([p.wins for p in self.players.values()], [7, 7])

    async def test_successful_delete_removes_the_match_from_autocomplete_choices(self) -> None:
        self.cog.bot.match_id_choices = {
            "all": [
                {"name": "Ann vs. Bob (R1)", "value": "R1", "search": "r1"},
                {"name": "Ann vs. Bob (R2)", "value": "R2", "search": "r2"},
            ],
            "111": [{"name": "vs. Bob (R1)", "value": "R1", "search": "r1"}],
            "222": [
                {"name": "vs. Ann (R1)", "value": "R1", "search": "r1"},
                {"name": "vs. Ann (R2)", "value": "R2", "search": "r2"},
            ],
        }
        await self.invoke(context())
        self.assertEqual([choice["value"] for choice in self.cog.bot.match_id_choices["all"]], ["R2"])
        self.assertEqual(self.cog.bot.match_id_choices["111"], [])
        self.assertEqual([choice["value"] for choice in self.cog.bot.match_id_choices["222"]], ["R2"])
        self.assertIn("delete", self.events)

    async def test_retry_after_record_deletion_failure_does_not_repeat_rollbacks(self) -> None:
        self.fail_delete = True
        self.cog.bot.match_id_choices = {
            "all": [{"name": "Ann vs. Bob (R1)", "value": "R1", "search": "r1"}],
            "111": [{"name": "vs. Bob (R1)", "value": "R1", "search": "r1"}],
        }
        failed = context()
        with self.assertRaises(OperationFailure):
            await self.invoke(failed)
        failed.send.assert_not_awaited()
        self.assertEqual([choice["value"] for choice in self.cog.bot.match_id_choices["all"]], ["R1"])
        self.assertEqual([choice["value"] for choice in self.cog.bot.match_id_choices["111"]], ["R1"])
        self.assertNotIn("delete", self.events)
        await self.invoke(context())
        self.assertEqual([p.elo for p in self.players.values()], [980, 1020])
        self.assertEqual(self.events, ["111", "222", "delete"])
        self.assertEqual(self.cog.bot.match_id_choices, {"all": [], "111": []})

    async def test_unlinked_match_does_not_change_a_players_current_elo(self) -> None:
        # Given: this player's rollback was already persisted.
        self.players["111"].matches = []
        # When
        await self.invoke(context())
        # Then: the match link is the atomic condition and is removed with the Elo adjustment.
        self.assertEqual(self.players["111"].elo, 1000)
        query, update = self.collection.update_one.await_args_list[0].args
        self.assertEqual(query, {"user_id": "111", "matches": DBRef("recorded_matches", "R1")})
        self.assertEqual(update, {"$inc": {"elo": -20}, "$pull": {"matches": DBRef("recorded_matches", "R1")}})


class TestResetAllConsistency(reset_fixture.DataResetFixture):


    async def test_reset_with_reserved_bases_requires_undo_and_preserves_all_data(self) -> None:
        # Given: an active reservation has a visible stored-base message.
        stored_message = deepcopy(self.message)
        stored_reservation = self.match.participants[0].base_store.model_copy(deep=True)
        self.bot.match_id_choices = {
            "all": [{"name": "Ann vs. Bob (1)", "value": "1", "search": "ann bob 1"}],
        }
        # When
        ctx = context()
        await self.invoke(ctx)
        # Then: reset cannot make itself an additional release reason.
        self.assertIn("Undo", ctx.send.await_args.args[0])
        self.assertIn("not reset", ctx.send.await_args.args[0])
        self.assertEqual(self.message, stored_message)
        self.assertEqual(self.match.participants[0].base_store, stored_reservation)
        self.assertTrue(self.match.participants[0].opponent_bases_stored)
        self.reset_players.assert_not_awaited()
        self.delete_recorded.assert_not_awaited()
        self.delete_matches.assert_not_awaited()
        self.match_collection.update_one.assert_not_awaited()
        self.bot.http.get_message.assert_not_awaited()
        self.bot.http.edit_message.assert_not_awaited()
        self.assertEqual(self.events, [])
        self.assertEqual(self.bot.match_id_choices["all"][0]["value"], "1")

    async def test_reset_preflights_every_match_before_deleting_an_unreserved_match(self) -> None:
        # Given: the first match is unreserved, while a later match still holds a slot.
        unreserved = self.match.model_copy(deep=True)
        unreserved.id = PydanticObjectId()
        unreserved.token = "UNRESERVED"
        unreserved.participants[0].base_store = None
        unreserved.participants[0].opponent_bases_stored = False
        Match.find_all().to_list.side_effect = lambda: [unreserved, self.match.model_copy(deep=True)]
        # When
        ctx = context()
        await self.invoke(ctx)
        # Then: even the earlier unreserved Match remains intact on refusal.
        self.assertIn("Undo", ctx.send.await_args.args[0])
        self.delete_matches.assert_not_awaited()
        self.reset_players.assert_not_awaited()
        self.delete_recorded.assert_not_awaited()
        self.assertEqual(self.events, [])

    async def test_reset_with_legacy_stored_flag_requires_undo(self) -> None:
        # Given: the legacy stored marker remains without a mapped BaseStore.
        self.match.participants[0].base_store = None
        # When
        ctx = context()
        with patch.object(data_commands, "clear_match_base_stores", new=AsyncMock(), create=True) as clear_stores:
            await self.invoke(ctx)
        # Then: the marker is retained and no opportunistic cleanup is attempted.
        clear_stores.assert_not_awaited()
        self.assertTrue(self.match.participants[0].opponent_bases_stored)
        self.assertIn("Undo", ctx.send.await_args.args[0])
        self.delete_matches.assert_not_awaited()
        self.reset_players.assert_not_awaited()
        self.delete_recorded.assert_not_awaited()

    async def test_unreserved_reset_keeps_the_existing_persistence_order(self) -> None:
        # Given: an allowed lifecycle action already released every reserved slot.
        self.match.participants[0].base_store = None
        self.match.participants[0].opponent_bases_stored = False
        self.clan.available_slots = list(BASE_STORE_SLOTS)
        self.bot.match_id_choices = {
            "all": [{"name": "Ann vs. Bob (1)", "value": "1", "search": "ann bob 1"}],
            "111": [{"name": "vs. Bob (1)", "value": "1", "search": "bob 1"}],
        }
        # When
        ctx = context()
        await self.invoke(ctx)
        # Then: only unreserved Match and player data are reset.
        self.assertTrue(ctx.send.await_args.args[0].startswith(str(SUCCESS_EMOJI)))
        self.assertLess(self.events.index("delete-matches"), self.events.index("free-clan"))
        self.assertLess(self.events.index("free-clan"), self.events.index("reset-players"))
        self.assertNotIn("clear-reservation", self.events)
        self.bot.http.edit_message.assert_not_awaited()
        self.bulk_delete_matches.assert_not_awaited()
        self.assertEqual(self.bot.match_id_choices, {})

    async def test_replacement_after_preflight_prevents_reset_and_resource_release(self) -> None:
        # Given: a reservation appears after preflight but before conditional Match deletion.
        self.match.participants[0].base_store = None
        self.match.participants[0].opponent_bases_stored = False
        self.replace_before_delete = True
        # When
        ctx = context()
        await self.invoke(ctx)
        # Then: the new reservation defeats deletion and retains all global player data.
        self.assertEqual(self.match.participants[0].base_store.reservation_id, "NEW")
        self.assertFalse(self.match_deleted)
        self.reset_players.assert_not_awaited()
        self.delete_recorded.assert_not_awaited()
        self.bulk_delete_matches.assert_not_awaited()
        self.assertNotIn("free-clan", self.events)
        self.assertIn("Undo", ctx.send.await_args.args[0])
        self.assertFalse(ctx.send.await_args.args[0].startswith(str(SUCCESS_EMOJI)))


class TestEditMatchFiles(unittest.IsolatedAsyncioTestCase):
    async def test_failed_edit_cannot_remove_a_concurrent_edit_file_of_the_same_author(self) -> None:
        files: dict[str, str] = {}
        first_written, second_done = asyncio.Event(), asyncio.Event()

        async def download(url: str, path: str) -> bool:
            files[path] = json.dumps({"players": {"111": {}}})
            if url == "good":
                first_written.set()
                async with asyncio.timeout(5):
                    await second_done.wait()
                return True
            files.pop(path, None)
            raise aiohttp.ClientPayloadError("interrupted after the file was opened")

        async def delete(path: str) -> None:
            del files[path]

        def attachment(url: str) -> MagicMock:
            return MagicMock(url=url, content_type="application/json; charset=utf-8")

        recorded = MagicMock(update=AsyncMock())
        cog = data_commands.DataCommands(MagicMock())
        good_ctx, bad_ctx = context(), context()
        good_ctx.author.id = bad_ctx.author.id = 111
        with patch.object(data_commands, "download_file", download), \
                patch.object(data_commands, "discard_file", delete), \
                patch.object(data_commands, "open", lambda path, _mode="r": io.StringIO(files[path]), create=True), \
                patch.object(data_commands, "RecordedMatch") as model:
            model.find_one = AsyncMock(return_value=recorded)
            # Given: one edit has downloaded its file while a second edit by the same author fails mid-download.
            good = asyncio.create_task(cog.data_edit_match.callback.func(cog, good_ctx, "R1", attachment("good")))
            async with asyncio.timeout(5):
                await first_written.wait()
            with self.assertRaises(aiohttp.ClientPayloadError):
                await cog.data_edit_match.callback.func(cog, bad_ctx, "R1", attachment("bad"))
            second_done.set()
            # When: the first edit continues.
            async with asyncio.timeout(5):
                await good

        # Then: it still persists its edit, reports success, and leaves no file behind.
        recorded.update.assert_awaited_once()
        self.assertTrue(good_ctx.send.await_args.args[0].startswith(str(SUCCESS_EMOJI)))
        self.assertEqual(files, {})


class TestExportMatchFiles(unittest.IsolatedAsyncioTestCase):
    async def test_failed_export_cannot_remove_a_concurrent_export_of_the_same_match(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        os.makedirs(os.path.join(folder, "temp"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder)
        recorded = MagicMock()
        recorded.model_dump.return_value = {"id": "R1", "players": {}}
        cog = data_commands.DataCommands(MagicMock())
        delivering_started, failure_done = asyncio.Event(), asyncio.Event()
        delivered = {}

        async def deliver(**kwargs):
            delivering_started.set()
            async with asyncio.timeout(5):
                await failure_done.wait()
            upload = kwargs["file"]
            with upload.open_file() as stream:
                delivered[upload.file_name] = json.loads(stream.read())

        delivering, failing = context(), context()
        delivering.send = AsyncMock(side_effect=deliver)
        failing.send = AsyncMock(side_effect=ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden")))
        with patch.object(data_commands, "RecordedMatch") as model:
            model.find_one = AsyncMock(return_value=recorded)
            # Given: one export is uploading while a second export of the same match fails to send.
            first = asyncio.create_task(cog.data_export_match.callback.func(cog, delivering, "R1"))
            async with asyncio.timeout(5):
                await delivering_started.wait()
            with self.assertRaises(ipy.errors.HTTPException):
                await cog.data_export_match.callback.func(cog, failing, "R1")
            failure_done.set()
            # When: the first upload reads its file.
            async with asyncio.timeout(5):
                await first

        # Then: it delivers the expected JSON under the usual name, and both exports cleaned up.
        self.assertEqual(delivered, {"R1.json": {"id": "R1", "players": {}}})
        self.assertEqual(os.listdir("temp"), [])

    async def test_failed_write_surfaces_its_error_and_leaves_no_partial_file(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        os.makedirs(os.path.join(folder, "temp"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder)
        error = TypeError("not JSON serializable")

        def partial_dump(_data, stream, **_kwargs):
            stream.write('{"id": ')
            raise error

        cog = data_commands.DataCommands(MagicMock())
        with patch.object(data_commands, "RecordedMatch") as model, \
                patch.object(data_commands.json, "dump", side_effect=partial_dump):
            model.find_one = AsyncMock(return_value=MagicMock())
            for _attempt in range(2):
                ctx = context()
                with self.assertRaises(TypeError) as raised:
                    await cog.data_export_match.callback.func(cog, ctx, "R1")
                self.assertIs(raised.exception, error)
                ctx.send.assert_not_awaited()

        self.assertEqual(os.listdir("temp"), [])

    async def test_cleanup_failure_cannot_replace_the_upload_error(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        os.makedirs(os.path.join(folder, "temp"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder)
        upload_error = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        recorded = MagicMock()
        recorded.model_dump.return_value = {"id": "R1"}
        ctx = context()
        ctx.send = AsyncMock(side_effect=upload_error)
        cog = data_commands.DataCommands(MagicMock())
        with patch.object(data_commands, "RecordedMatch") as model, \
                patch.object(file_helpers, "delete_file", AsyncMock(side_effect=PermissionError("locked"))), \
                self.assertLogs(level="ERROR") as logs:
            model.find_one = AsyncMock(return_value=recorded)
            # When: the upload fails and removing the scratch file fails too.
            with self.assertRaises(ipy.errors.HTTPException) as raised:
                await cog.data_export_match.callback.func(cog, ctx, "R1")

        # Then: the caller sees the upload error, and the cleanup failure is logged instead.
        self.assertIs(raised.exception, upload_error)
        self.assertIsInstance(logs.records[0].exc_info[1], PermissionError)
