import unittest
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from tests.integration._mongo import disposable_mongo_uri

from elo_bot.db import BaseLayout
from elo_bot.features.bases.layouts.queries import _one_listed_base, _public_list_query

# Bases are inserted in this order; records are [attacker, stars, destruction] plus the attack time when known.
RECORDS = {
    1: [],
    2: [["u", 1, 50, 100]],
    3: [["u", 2, 80, 50], ["u", 1, 80, 300]],
    4: [["u", 1, 70]],
    5: [["u", 2, 60, 200], ["u", 1, 60, 250]],
    6: [["u", 3, 100, 150]] * 3,
}
EXPECTED_ORDERS = {
    "best": [2, 4, 5, 3, 6, 1],
    "worst": [6, 3, 5, 4, 2, 1],
    # Without a rating snapshot all six bases use performance, including the empty base last.
    "elo_hi": [2, 4, 5, 3, 6, 1],
    "elo_lo": [6, 3, 5, 4, 2, 1],
    "most": [6, 3, 5, 2, 4, 1],
    "fewest": [1, 2, 4, 3, 5, 6],
    "recent": [3, 5, 6, 2, 4, 1],
    "newest": [6, 5, 4, 3, 2, 1],
    "oldest": [1, 2, 3, 4, 5, 6],
}


class TestBaseListSorts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                  serverSelectionTimeoutMS=3000)
        self.addAsyncCleanup(client.close)
        database = client[f"elo_base_list_sorts_it_{uuid4().hex}"]
        self.addAsyncCleanup(client.drop_database, database.name)
        await init_beanie(database=database, document_models=[BaseLayout], skip_indexes=True)
        for number, records in RECORDS.items():
            await BaseLayout(district="Barbarian Camp", link=f"https://link.example/{number}", image_url="image",
                             records=records, expiration_date=0, quality="Excellent").insert()
        # Filtered out by quality and district.
        await BaseLayout(district="Barbarian Camp", link="https://link.example/private", image_url="image",
                         records=[["u", 0, 10, 999]], expiration_date=0, quality="Private").insert()
        await BaseLayout(district="Wizard Valley", link="https://link.example/other", image_url="image",
                         records=[["u", 0, 10, 999]], expiration_date=0, quality="Excellent").insert()
        self.bot = type("Bot", (), {"user": type("User", (), {"id": 0})()})()

    async def test_every_sort_pages_through_the_filtered_bases_in_order(self):
        for sort, expected in EXPECTED_ORDERS.items():
            with self.subTest(sort=sort):
                shown = []
                for index in range(len(expected)):
                    query = _public_list_query(self.bot, "Barbarian Camp", "Any", "Any")
                    base, total = await _one_listed_base(query, index, sort)
                    self.assertEqual(total, len(expected))
                    shown.append(int(base.link.rsplit("/", 1)[1]))

                self.assertEqual(shown, expected)
                past_end = _public_list_query(self.bot, "Barbarian Camp", "Any", "Any")
                self.assertEqual(await _one_listed_base(past_end, len(expected), sort), (None, len(expected)))


if __name__ == "__main__":
    unittest.main()
