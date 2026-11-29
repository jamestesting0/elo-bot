import os
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError

from scripts.check_base_link_index import check_index


class TestBaseLinkIndexMaintenance(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # This suite is also usable from the pre-guard main. Refuse any non-explicit loopback.
        uri = os.environ.get("INTEGRATION_MONGO_URI", "")
        parsed = urlsplit(uri)
        if (parsed.scheme != "mongodb" or parsed.hostname != "127.0.0.1" or not parsed.port or
                "," in parsed.netloc or parsed.username is not None):
            raise RuntimeError("Base-link migration tests require an explicit disposable IPv4 loopback endpoint.")
        client = AsyncMongoClient(uri, directConnection=True, serverSelectionTimeoutMS=3000)
        self.database = client[f"elo_base_link_it_{uuid4().hex}"]
        self.addAsyncCleanup(client.close)
        self.addAsyncCleanup(client.drop_database, self.database.name)
        self.bases = self.database.base_layouts

    async def test_clean_install_dry_run_does_not_write_and_apply_is_idempotent(self):
        self.assertEqual(await check_index(self.database), {"server_state_present": False, "index": "missing"})
        self.assertEqual(await self.database.list_collection_names(), [])
        await self.database.server_state.insert_one({"_id": "server"})
        self.assertEqual(await check_index(self.database, apply=True),
                         {"server_state_present": True, "index": "created"})
        self.assertEqual((await check_index(self.database, apply=True))["index"], "present")
        await self.bases.insert_one({"link": "synthetic"})
        with self.assertRaises(DuplicateKeyError):
            await self.bases.insert_one({"link": "synthetic"})

    async def test_duplicate_and_invalid_data_block_before_creating_index(self):
        await self.bases.insert_many([{"link": "synthetic"}, {"link": "synthetic"}])
        self.assertEqual((await check_index(self.database, apply=True))["index"], "duplicate_links")
        self.assertNotIn("link_1", await self.bases.index_information())
        self.assertEqual(await self.bases.count_documents({}), 2)
        await self.bases.delete_many({})
        await self.bases.insert_one({"link": 456})
        self.assertEqual((await check_index(self.database, apply=True))["index"], "invalid_links")
        self.assertNotIn("link_1", await self.bases.index_information())

    async def test_compatible_nonstandard_name_is_preserved(self):
        await self.bases.create_index("link", unique=True, name="existing_unique")
        self.assertEqual((await check_index(self.database, apply=True))["index"], "present")
        self.assertEqual(set(await self.bases.index_information()), {"_id_", "existing_unique"})

    async def test_conflicting_partial_unique_index_is_not_replaced(self):
        await self.bases.create_index("link", unique=True, partialFilterExpression={"link": {"$type": "string"}})
        original = await self.bases.index_information()
        self.assertEqual((await check_index(self.database, apply=True))["index"], "conflicting_index")
        self.assertEqual(await self.bases.index_information(), original)

    async def test_collection_with_custom_collation_requires_operator_review(self):
        await self.database.create_collection("base_layouts", collation={"locale": "en", "strength": 2})
        self.assertEqual((await check_index(self.database, apply=True))["index"], "unsupported_collection_collation")
        self.assertEqual(set(await self.bases.index_information()), {"_id_"})


    async def test_duplicate_arriving_after_scan_still_prevents_index_build(self):
        create_index = type(self.bases).create_index
        await self.bases.insert_one({"link": "synthetic"})

        async def write_before_build(collection, *args, **kwargs):
            await collection.insert_one({"link": "synthetic"})
            return await create_index(collection, *args, **kwargs)

        with patch.object(type(self.bases), "create_index", write_before_build):
            with self.assertRaises(DuplicateKeyError):
                await check_index(self.database, apply=True)
        self.assertNotIn("link_1", await self.bases.index_information())
        self.assertEqual(await self.bases.count_documents({}), 2)
