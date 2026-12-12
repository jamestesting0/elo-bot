from datetime import timedelta
from uuid import uuid4
from beanie import init_beanie
from bson import ObjectId
from pymongo import AsyncMongoClient
from tests.integration._mongo import disposable_mongo_uri

from elo_bot.features.bases.fingerprints.jobs import claim_tasks, materialize_outbox
from elo_bot.db.fingerprint_types import ExtractionState, utcnow
from elo_bot.db import BaseExtractionRun, BaseFingerprintTask, BaseLayout, Match, Season


class FingerprintPersistenceStateMixin:
    async def asyncSetUp(self):
        self.client = AsyncMongoClient(disposable_mongo_uri("INTEGRATION_MONGO_URI"), directConnection=True, serverSelectionTimeoutMS=2000, tz_aware=True)
        self.database = self.client[f"fingerprint_test_{uuid4().hex}"]
        await init_beanie(database=self.database,
                          document_models=[BaseLayout, BaseFingerprintTask, BaseExtractionRun, Match, Season])
        self.base = BaseLayout(id=ObjectId.from_datetime(utcnow() - timedelta(days=1)), district="Barbarian Camp",
                               link="base", image_url="https://cdn.example/base.png", quality="Good",
                               expiration_date=1, records=[{"keep": True}],
                               fingerprint_extraction=ExtractionState(source_revision=0))
        await self.base.insert()

    async def asyncTearDown(self):
        await self.client.drop_database(self.database.name)
        await self.client.close()

    async def claim(self):
        await materialize_outbox()
        return (await claim_tasks(None, 1, "test-worker"))[0]
