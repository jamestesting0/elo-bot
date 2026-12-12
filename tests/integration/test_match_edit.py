import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from tests.integration._mongo import disposable_mongo_uri

from elo_bot.db.final_models import FinalMatchResult
from elo_bot.extensions import data as data_commands
from elo_bot.features.results import edits, records
from elo_bot.db import BaseLayout, EloFinal, Match, MatchDistrictStats, MatchPlayerStats, Player, RecordedMatch
from elo_bot.db.match_edit_models import MATCH_EDIT_DRAFT_INDEXES, MatchEditDraft
from elo_bot.db.token_models import ParticipantStake, TokenAward
from elo_bot.features.finals import persistence
from elo_bot.features.players.data_boundary import PLAYER_DATA_BOUNDARY
from elo_bot.features.results.edits import (
    CHANGED,
    EXPIRED,
    MatchEditError,
    load_match_edit,
    open_match_edit,
    save_match_edit,
    store_match_edit,
    with_elo_change,
    with_score,
)

DISTRICTS = ("Wizard Valley", "Balloon Lagoon", "Dragon Cliffs")


def stats(opponent: str, scores: list[tuple[int, int]], opponent_scores: list[tuple[int, int]], change: int,
          won: bool) -> MatchPlayerStats:
    return MatchPlayerStats(
        stars=sum(s for s, _ in scores), destruction=sum(d for _, d in scores),
        opponent_stars=sum(s for s, _ in opponent_scores), opponent_destruction=sum(d for _, d in opponent_scores),
        opponent=opponent, elo_change=change, won=won,
        districts={district: MatchDistrictStats(stars=s, destruction=d, base_quality="Excellent")
                   for district, (s, d) in zip(DISTRICTS, scores)},
    )


SEN = [(3, 100), (2, 91), (2, 85)]
DOM = [(2, 88), (2, 94), (2, 79)]


class TestMatchEdit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                  serverSelectionTimeoutMS=3000)
        self.addAsyncCleanup(client.close)
        database = client[f"elo_match_edit_it_{uuid4().hex}"]
        self.addAsyncCleanup(client.drop_database, database.name)
        await init_beanie(database=database, document_models=[
            BaseLayout, EloFinal, FinalMatchResult, Match, Player, RecordedMatch, MatchEditDraft, TokenAward, ParticipantStake,
        ], skip_indexes=True)
        await MatchEditDraft.get_pymongo_collection().create_indexes(MATCH_EDIT_DRAFT_INDEXES)
        self.enterContext(patch.object(persistence, "_TRANSACTIONS_SUPPORTED", False))

        # Given: "1" beat "2" in match 7 (+15/-15); "1" also played match 6 against someone else.
        self.record = await RecordedMatch(id="7", time=1700000000, operation_key="abc:op", players={
            "1": stats("2", SEN, DOM, 15, True), "2": stats("1", DOM, SEN, -15, False),
        }).insert()
        other = await RecordedMatch(id="6", time=1690000000, players={
            "1": stats("3", [(3, 100)] * 3, [(1, 50)] * 3, 20, True),
            "3": stats("1", [(1, 50)] * 3, [(3, 100)] * 3, -20, False),
        }).insert()
        await Player(id="1", user_id="1", tag="#1", elo=1335, highest_elo=1340, wins=2,
                     matches=[other, self.record]).insert()
        await Player(id="2", user_id="2", tag="#2", elo=1290, highest_elo=1300, wins=0, matches=[self.record]).insert()

    async def flipped_draft(self) -> MatchEditDraft:
        draft = await open_match_edit(self.record, "9", {"1": "SenFGr", "2": "Dominik"})
        edited = with_score(with_score(draft.edited, 1, 0, "3.100"), 1, 2, "3.100")
        edited = with_elo_change(with_elo_change(edited, 0, -14), 1, 14)
        return await store_match_edit(draft, edited)

    async def test_save_rewrites_the_record_and_moves_each_players_elo(self):
        draft = await self.flipped_draft()

        draft = await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

        saved = await RecordedMatch.get("7")
        sen, dom = saved.players["1"], saved.players["2"]
        self.assertEqual((sen.stars, sen.destruction, sen.won, sen.elo_change), (7, 276, False, -14))
        self.assertEqual((dom.stars, dom.destruction, dom.won, dom.elo_change), (8, 294, True, 14))
        self.assertEqual((sen.opponent_stars, sen.opponent_destruction), (8, 294))
        self.assertEqual(dom.districts["Dragon Cliffs"], MatchDistrictStats(stars=3, destruction=100,
                                                                            base_quality="Excellent"))
        self.assertEqual(saved.operation_key, "abc:op")
        players = {player.user_id: player for player in await Player.find_all().to_list()}
        # Elo moves by the difference: -29 and +29. The highest Elo only rises.
        self.assertEqual((players["1"].elo, players["1"].highest_elo, players["1"].wins), (1306, 1340, 1))
        self.assertEqual((players["2"].elo, players["2"].highest_elo, players["2"].wins), (1319, 1319, 1))
        self.assertAlmostEqual(players["2"].avg_stars, 8 / 3)
        self.assertEqual([match.ref.id for match in players["1"].matches], ["6", "7"])
        # The card now shows the saved match with nothing left to save.
        self.assertEqual(draft.original, draft.edited)
        self.assertEqual(draft.elos, {"1": 1306, "2": 1319})
        self.assertEqual((await load_match_edit(str(draft.id), "9")).original, draft.edited)

    async def test_edit_updates_only_the_linked_defense_and_preserves_its_snapshots(self):
        key = "op:base:0:2"
        other = ["2", 2, 79, 1600000000, "another:base:0:2"]
        base = await BaseLayout(district="Dragon Cliffs", link="link", image_url="image", quality="Excellent",
                                expiration_date=1900000000, records=[[*other[:4], key], other]).insert()
        player = self.record.players["2"]
        player.matched_elo = 1031
        player.highest_elo_at_match = 1249
        slot = player.districts["Dragon Cliffs"]
        slot.tier_revision = 2
        slot.layout_id, slot.defense_key, slot.defended_at = base.id, key, 1600000000
        await self.record.replace()
        await save_match_edit(await self.flipped_draft(), PLAYER_DATA_BOUNDARY.generation)
        saved = (await RecordedMatch.get("7")).players["2"]
        self.assertEqual((saved.matched_elo, saved.highest_elo_at_match), (1031, 1249))
        self.assertEqual(saved.districts["Dragon Cliffs"].tier_revision, 2)
        self.assertEqual((await BaseLayout.get(base.id)).records, [["2", 3, 100, 1600000000, key], other])

    async def test_save_refuses_a_match_changed_since_the_editor_opened(self):
        draft = await self.flipped_draft()
        await RecordedMatch.get_pymongo_collection().update_one({"_id": "7"}, {"$set": {"players.1.elo_change": 16}})

        with self.assertRaisesRegex(MatchEditError, CHANGED):
            await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

        self.assertEqual((await RecordedMatch.get("7")).players["2"].won, False)
        self.assertEqual([player.elo for player in await Player.find_all().to_list()], [1335, 1290])

    async def test_a_winner_change_is_refused_when_the_winner_was_paid_tokens(self):
        draft = await self.flipped_draft()
        await TokenAward(id="activity:abc:1", source="abc", user_id="1", kind="activity_reward", amount=200,
                         revision="op", paid=200, pending=False).insert()

        with self.assertRaisesRegex(MatchEditError, "paid tokens by its winner"):
            await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

        self.assertEqual((await RecordedMatch.get("7")).players["1"].won, True)
        self.assertEqual([player.elo for player in await Player.find_all().to_list()], [1335, 1290])

    async def test_an_edit_made_during_a_save_stays_as_the_next_unsaved_change(self):
        draft = await self.flipped_draft()
        # Another modal on the same card changes the time while this save is running.
        await store_match_edit(await load_match_edit(str(draft.id), "9"),
                               draft.edited.model_copy(update={"time": 1600000000}))

        saved = await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

        self.assertEqual((await RecordedMatch.get("7")).time, 1700000000)
        self.assertEqual(saved.original.time, 1700000000)
        self.assertEqual(saved.edited.time, 1600000000)
        self.assertEqual(saved.edited.players, saved.original.players)

    async def test_card_delete_refuses_a_match_changed_since_the_card_showed_it(self):
        cog = data_commands.DataCommands(MagicMock())
        shown = (await open_match_edit(self.record, "9", {})).original
        await RecordedMatch.get_pymongo_collection().update_one({"_id": "7"}, {"$set": {"players.1.elo_change": 16}})

        with patch.object(data_commands, "forget_match_id_choice") as forget:
            refused = await cog._delete_match("7", PLAYER_DATA_BOUNDARY.generation, shown)
            self.assertIn(CHANGED, refused)
            self.assertIsNotNone(await RecordedMatch.get("7"))

            current = (await open_match_edit(await RecordedMatch.get("7"), "9", {})).original
            deleted = await cog._delete_match("7", PLAYER_DATA_BOUNDARY.generation, current)

        self.assertIn("successfully deleted", deleted)
        forget.assert_awaited_once()
        self.assertIsNone(await RecordedMatch.get("7"))
        self.assertEqual([player.elo for player in await Player.find_all().to_list()], [1319, 1305])

    async def test_save_waits_out_and_refuses_a_resubmission_in_progress(self):
        match_id = "0123456789abcdef01234567"
        await RecordedMatch.get_pymongo_collection().update_one({"_id": "7"}, {"$set": {"operation_key": f"{match_id}:op"}})
        self.record = await RecordedMatch.get("7")
        draft = await self.flipped_draft()
        # `/match resubmit` has moved this record into previous_record and has not finished.
        resubmitting = SimpleNamespace(id=match_id, token="TOKEN",
                                       result_operation=SimpleNamespace(completed=False, cancelled=False))
        with patch.object(edits.Match, "get", AsyncMock(return_value=resubmitting)) as get:
            with self.assertRaisesRegex(MatchEditError, "being recorded"):
                await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

        self.assertEqual(get.await_args_list[0].args, (match_id,))
        self.assertEqual((await RecordedMatch.get("7")).players["1"].won, True)
        self.assertEqual([player.elo for player in await Player.find_all().to_list()], [1335, 1290])

    async def test_a_stats_refresh_retries_when_an_edit_lands_during_it(self):
        draft = await self.flipped_draft()
        real = RecordedMatch.find

        class History:
            def __init__(self, *args):
                self.query = real(*args)

            async def to_list(self):
                rows = await self.query.to_list()
                if not edited.done():
                    # The editor saves after this refresh read the old scores, before it writes.
                    edited.set_result(await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation))
                return rows

        edited = asyncio.get_running_loop().create_future()
        with patch.object(records, "RecordedMatch", SimpleNamespace(find=History)):
            player = await records.refresh_player_stats("2")

        stored = await Player.find_one(Player.user_id == "2")
        self.assertEqual((player.wins, stored.wins), (1, 1))
        self.assertAlmostEqual(stored.avg_stars, 8 / 3)

    async def test_delete_and_save_refuse_a_record_whose_resubmission_is_in_progress(self):
        match_id = "0123456789abcdef01234567"
        cog = data_commands.DataCommands(MagicMock())
        # `/match resubmit` moved this record into previous_record, so no match names it as its record.
        resubmitting = SimpleNamespace(id=match_id, token="TOKEN",
                                       result_operation=SimpleNamespace(completed=False, cancelled=False))
        # Newer records name their match in the key; older ones have no key and are found by their ID.
        for key in (f"{match_id}:op", None):
            with self.subTest(operation_key=key):
                await RecordedMatch.get_pymongo_collection().update_one({"_id": "7"}, {"$set": {"operation_key": key}})
                self.record = await RecordedMatch.get("7")
                draft = await self.flipped_draft()
                with patch.object(Match, "get", AsyncMock(return_value=resubmitting)), \
                        patch.object(Match, "find_one", AsyncMock(
                            side_effect=lambda query, *_a, **_k: resubmitting if "$or" in query else None)) as by_id:
                    message = await cog._delete_match("7", PLAYER_DATA_BOUNDARY.generation, draft.original)
                    with self.assertRaisesRegex(MatchEditError, "being recorded"):
                        await save_match_edit(draft, PLAYER_DATA_BOUNDARY.generation)

                self.assertEqual(message, data_commands.RESULT_IN_PROGRESS)
                if key is None:
                    self.assertEqual(by_id.await_args.args[0], {"$or": [
                        {"result_operation.previous_record.id": "7"}, {"recorded_match_id": "7"}]})
                self.assertEqual((await RecordedMatch.get("7")).players["1"].won, True)
                self.assertEqual([player.elo for player in await Player.find_all().to_list()], [1335, 1290])

    async def test_an_older_card_cannot_overwrite_a_newer_edit(self):
        draft = await open_match_edit(self.record, "9", {})
        stale = await load_match_edit(str(draft.id), "9")
        await store_match_edit(draft, with_elo_change(draft.edited, 0, 20))

        with self.assertRaisesRegex(MatchEditError, EXPIRED):
            await store_match_edit(stale, with_elo_change(stale.edited, 0, 30))

        self.assertEqual((await load_match_edit(str(draft.id), "9")).edited.players["1"].elo_change, 20)
        with self.assertRaisesRegex(MatchEditError, "another user's components"):
            await load_match_edit(str(draft.id), "10")


if __name__ == "__main__":
    unittest.main()
