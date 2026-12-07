import unittest
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from tests.integration._mongo import disposable_mongo_uri

from elo_bot.db import Helper
from elo_bot.db.system_models import HelperHistory
from elo_bot.extensions.helper import helper_accounts, ranked_helpers


def hosted(war_sides: int, live_matches: int) -> list[HelperHistory]:
    return ([HelperHistory(time=0, player1="p")] * war_sides
            + [HelperHistory(time=0, player1="p", player2="q")] * live_matches)


class TestHelperRankings(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                  serverSelectionTimeoutMS=3000)
        self.addAsyncCleanup(client.close)
        database = client[f"elo_helper_rankings_it_{uuid4().hex}"]
        self.addAsyncCleanup(client.drop_database, database.name)
        await init_beanie(database=database, document_models=[Helper], skip_indexes=True)
        # Inserted in this order; a war side counts 0.5 and a live match 1.
        for user_id, points, history in (("a", 3, hosted(4, 0)), ("b", 7.5, hosted(1, 1)),
                                         ("c", 3, hosted(0, 2)), ("d", 0, [])):
            await Helper(user_id=user_id, points=points, history=history, accounts=[f"#{user_id.upper()}"]).insert()
        # Written before the fields had defaults; a missing value counts as zero.
        await Helper.get_pymongo_collection().insert_one({"user_id": "e"})

    async def test_rankings_score_each_metric_best_first_with_ties_in_insertion_order(self):
        for lb_type, expected in (
            ("Points", [("b", 7.5), ("a", 3), ("c", 3), ("d", 0), ("e", 0)]),
            ("Matches Host", [("a", 2), ("c", 2), ("b", 1.5), ("d", 0), ("e", 0)]),
        ):
            with self.subTest(lb_type=lb_type):
                ranked = await ranked_helpers(lb_type)
                self.assertEqual([(helper.user_id, helper.score) for helper in ranked], expected)

    async def test_account_lookup_returns_every_helpers_accounts(self):
        accounts = {helper.user_id: helper.accounts for helper in await helper_accounts()}

        self.assertEqual(accounts, {"a": ["#A"], "b": ["#B"], "c": ["#C"], "d": ["#D"], "e": []})


if __name__ == "__main__":
    unittest.main()
