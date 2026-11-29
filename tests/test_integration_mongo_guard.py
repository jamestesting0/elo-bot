import os
import unittest
from unittest.mock import patch

from tests.integration._mongo import disposable_mongo_uri


class TestIntegrationMongoTarget(unittest.TestCase):
    def test_disposable_loopback_uris(self):
        for host in ("127.0.0.1", "localhost", "[::1]"):
            uri = f"mongodb://{host}:27028/?replicaSet=rs0"
            with self.subTest(uri=uri), patch.dict(os.environ, {"INTEGRATION_MONGO_URI": uri}, clear=True):
                self.assertEqual(disposable_mongo_uri("INTEGRATION_MONGO_URI"), uri)

    def test_rejects_implicit_or_nonlocal_database_configuration(self):
        for uri in ("", "mongodb+srv://localhost", "mongodb://localhost", "mongodb://shared.example:27017",
                    "mongodb://localhost:27028,db.example:27017", "mongodb://a:b@localhost:27028",
                    "mongodb://localhost:not-a-port", "mongodb://localhost:0"):
            with self.subTest(uri=uri), patch.dict(os.environ, {"FINAL_TEST_MONGO_URI": uri}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "disposable loopback"):
                    disposable_mongo_uri("FINAL_TEST_MONGO_URI")
