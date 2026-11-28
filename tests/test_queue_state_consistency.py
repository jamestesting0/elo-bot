import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from beanie import Link, PydanticObjectId
from beanie.odm.fields import LinkInfo, LinkTypes
from beanie.odm.settings.document import DocumentSettings
from bson import DBRef
from pydantic import JsonValue

from elo_bot.features.queue.state import (
    add_player_to_queue,
    get_closest_elo_difference,
    get_last_opponent,
    get_match_queue,
    normalize_queue_timestamps,
    remove_player_from_queue,
)
from elo_bot.db import Player, Queue, RecordedMatch


def recorded_match(match_id: str, opponent: str) -> RecordedMatch:
    return RecordedMatch.model_construct(id=match_id, players={"111": SimpleNamespace(opponent=opponent)})


def reference(match_id: str) -> Link:
    return Link(DBRef("recorded_matches", match_id), RecordedMatch)


class TestQueueLookups(unittest.IsolatedAsyncioTestCase):
    async def test_last_opponent_reads_only_the_newest_recorded_match(self) -> None:
        cases = [
            ("references only", [reference("3"), reference("11"), reference("7")], "11"),
            ("newest already loaded", [reference("3"), recorded_match("12", "loaded"), reference("7")], None),
        ]
        for label, history, fetched_id in cases:
            with self.subTest(label):
                # Given: a history in storage order, not id order.
                player = Player.model_construct(user_id="111", matches=history)
                newest = recorded_match("11", "fetched")
                with patch.object(RecordedMatch, "get", new=AsyncMock(return_value=newest)) as get:
                    # When
                    opponent = await get_last_opponent(player)
                # Then: only the highest match id is read, and the rest of the history stays unloaded.
                if fetched_id is None:
                    self.assertEqual(opponent, "loaded")
                    get.assert_not_awaited()
                else:
                    self.assertEqual(opponent, "fetched")
                    self.assertEqual(get.await_args.args, (fetched_id,))
                self.assertIsInstance(player.matches[0], Link)

    async def test_dangling_newest_reference_uses_the_newest_stored_match(self) -> None:
        cases = [
            ("older matches exist", [recorded_match("3", "older"), recorded_match("7", "newer")], "newer"),
            ("whole history dangling", [], None),
        ]
        for label, stored, expected in cases:
            with self.subTest(label):
                # Given: the newest reference points at a deleted match.
                player = Player.model_construct(user_id="111", matches=[reference("3"), reference("11"), reference("7")])
                with patch.object(RecordedMatch, "get", new=AsyncMock(return_value=None)), \
                        patch.object(RecordedMatch, "find") as find:
                    find.return_value.to_list = AsyncMock(return_value=stored)
                    # When / Then: the result matches a fully fetched history, which drops dangling links.
                    self.assertEqual(await get_last_opponent(player), expected)
                find.assert_called_once_with({"_id": {"$in": ["3", "11", "7"]}})

    async def test_closest_elo_difference_reads_only_other_players_elo(self) -> None:
        for others, expected in (([SimpleNamespace(elo=1180), SimpleNamespace(elo=930)], 70), ([], None)):
            with self.subTest(expected=expected), patch("elo_bot.features.queue.state.Player") as model:
                model.find.return_value.project.return_value.to_list = AsyncMock(return_value=others)
                difference = await get_closest_elo_difference(Player.model_construct(user_id="111", elo=1000))
                self.assertEqual(difference, expected)
                model.find.assert_called_once_with({"user_id": {"$ne": "111"}})
                self.assertEqual(set(model.find.return_value.project.call_args.args[0].model_fields), {"elo"})

    async def test_queue_lookup_loads_players_without_their_match_history(self) -> None:
        queue = Queue.model_construct(tier=3)
        with patch("elo_bot.features.queue.state.Queue") as model:
            model.find_one = AsyncMock(return_value=queue)
            self.assertIs(await get_match_queue(3), queue)
        self.assertEqual(model.find_one.await_args.kwargs, {"fetch_links": True, "nesting_depth": 1})


class TestQueueStateConsistency(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for model in (Player, Queue):
            settings = patch.object(model, "_document_settings", DocumentSettings(
                name=model.__name__, use_state_management=True,
                state_management_replace_objects=getattr(model.Settings, "state_management_replace_objects", False),
            ))
            settings.start()
            self.addCleanup(settings.stop)
        collection = patch.object(Player, "get_pymongo_collection", return_value=SimpleNamespace(name="players"))
        collection.start()
        self.addCleanup(collection.stop)
        links = patch.object(Queue, "_link_fields", {
            "players": LinkInfo(field_name="players", lookup_field_name="players", document_class=Player,
                                link_type=LinkTypes.LIST),
        })
        links.start()
        self.addCleanup(links.stop)
        self.player = Player.model_construct(id="111", user_id="111", tag="#A", elo=1000, highest_elo=1000)
        self.queue = Queue.model_construct(
            id=PydanticObjectId(), tier=3, players=[self.player], entered_at={"111": 10.0},
        )
        self.queue._save_state()

    async def _updates(self) -> dict[str, JsonValue]:
        database = AsyncMock(return_value=self.queue)
        with patch.object(Queue, "set", new=database):
            await self.queue.save_changes()
        database.assert_awaited_once()
        return database.await_args.args[0]

    async def test_dequeue_removes_timestamp_so_rejoin_gets_a_new_age(self) -> None:
        # Given: Mongo contains an existing membership and its initial enqueue time.
        persisted = deepcopy(self.queue.get_saved_state())

        # When: the real removal helper and model save persist a dequeue.
        remove_player_from_queue(self.queue, "111")
        updates = await self._updates()
        persisted.update(updates)

        # Then: reloading and rejoining cannot reuse the old timestamp.
        reloaded = Queue.model_construct(
            id=self.queue.id, tier=3, players=persisted["players"], entered_at=persisted["entered_at"],
        )
        add_player_to_queue(reloaded, self.player, entered_at=1000.0)
        self.assertEqual(reloaded.entered_at, {"111": 1000.0})

    async def test_normalization_clears_orphan_timestamps_from_storage(self) -> None:
        # Given: a legacy queue has a timestamp for a player who is no longer queued.
        self.queue.entered_at["222"] = 1.0
        self.queue._save_state()

        # When: normalization removes the orphan entry.
        self.assertTrue(normalize_queue_timestamps(self.queue, now=1000.0))
        updates = await self._updates()

        # Then: the exact surviving map is persisted, including its deletion.
        self.assertEqual(updates, {"entered_at": {"111": 10.0}})

    async def test_timestamp_addition_keeps_unchanged_memberships_out_of_the_write(self) -> None:
        # Given: a queued player lacks its timestamp.
        self.queue.entered_at = {}
        self.queue._save_state()

        # When: normalization fills the timestamp.
        self.assertTrue(normalize_queue_timestamps(self.queue, now=1000.0))
        updates = await self._updates()

        # Then: only the timestamp map is replaced.
        self.assertEqual(updates, {"entered_at": {"111": 1000.0}})
