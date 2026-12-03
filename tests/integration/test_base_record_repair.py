import unittest
from uuid import uuid4

from pymongo import AsyncMongoClient

from tests.integration._mongo import disposable_mongo_uri

from scripts.repair_base_records import repair_records

VALID = [["111", 2, 80, 1700000000], ["222", 3, 100], ["333", 0, 45.0]]


class TestBaseRecordRepair(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True,
                                  serverSelectionTimeoutMS=3000)
        self.addAsyncCleanup(client.close)
        self.database = client[f"elo_base_record_repair_it_{uuid4().hex}"]
        self.addAsyncCleanup(client.drop_database, self.database.name)
        self.bases = self.database.base_layouts
        # Given: one clean base and one holding impossible values among valid ones.
        await self.bases.insert_many([
            {"_id": "clean", "district": "Capital Peak", "records": VALID},
            {"_id": "broken", "district": "Builder's Workshop", "records": [
                VALID[0], ["444", 86, 2], VALID[1], ["555", 2, 180], ["666", "2", 80], ["777", 2], VALID[2],
            ]},
        ])
        self.match = {"id": "M1", "players": {
            "a": {"districts": {"Capital Peak": {"stars": 2, "destruction": 90}}},
            "b": {"districts": {"Capital Peak": {"stars": 3, "destruction": 100},
                                "Wizard Valley": {"stars": 85, "destruction": 2}}},
        }}
        await self.database.recorded_matches.insert_one(dict(self.match))

    async def test_dry_run_reports_without_writing(self):
        result = await repair_records(self.database)

        self.assertEqual(result["invalid_records"], 4)
        self.assertEqual(result["removed_records"], 0)
        self.assertEqual([base["base_id"] for base in result["bases"]], ["broken"])
        self.assertEqual([entry["index"] for entry in result["bases"][0]["invalid"]], [1, 3, 4, 5])
        self.assertNotIn("444", str(result))
        self.assertEqual(len((await self.bases.find_one({"_id": "broken"}))["records"]), 7)
        self.assertEqual(result["recorded_match_scores"],
                         [{"match_id": "M1", "player": 2, "district": "Wizard Valley", "values": [85, 2]}])

    async def test_apply_removes_only_impossible_records(self):
        result = await repair_records(self.database, apply=True)

        self.assertEqual(result["removed_records"], 4)
        self.assertEqual((await self.bases.find_one({"_id": "broken"}))["records"], VALID)
        self.assertEqual((await self.bases.find_one({"_id": "clean"}))["records"], VALID)
        self.assertEqual((await repair_records(self.database))["invalid_records"], 0)
        # Recorded matches are reported, never changed.
        stored = await self.database.recorded_matches.find_one({"id": "M1"}, {"_id": 0})
        self.assertEqual(stored, self.match)


if __name__ == "__main__":
    unittest.main()
