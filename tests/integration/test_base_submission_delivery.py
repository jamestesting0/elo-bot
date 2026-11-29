import asyncio
import os
import unittest
from uuid import uuid4

from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.db import PendingBaseSubmission
from elo_bot.db.base_submission_models import SubmissionRejection


class TestBaseSubmissionDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        client = AsyncMongoClient(os.environ["INTEGRATION_MONGO_URI"], serverSelectionTimeoutMS=2000)
        database = client[f"base_submission_delivery_test_{uuid4().hex}"]
        self.addAsyncCleanup(client.close)
        self.addAsyncCleanup(client.drop_database, database.name)
        await init_beanie(database=database, document_models=[PendingBaseSubmission])

    async def test_delivery_claim_is_exclusive_and_old_claim_cannot_acknowledge(self) -> None:
        await PendingBaseSubmission(
            id="9001", link="https://example.invalid/base", image_url="https://example.invalid/image",
            submitter_id="123", submitter_display="Submitter", builder_display="Unknown",
            district="Capital Peak", proposed_quality="Good",
        ).insert()

        row = await PendingBaseSubmission.get("9001")
        self.assertTrue(await row.claim_resolution(SubmissionRejection(reviewer_id="456", reason="Test")))
        first, second = await asyncio.gather(
            PendingBaseSubmission.get("9001"), PendingBaseSubmission.get("9001"),
        )
        claims = [{"notification_claim": claim, "notification_claim_expires": 10}
                  for claim in ("worker-a", "worker-b")]
        expected = {"notification_claim": None, "notification_message_id": None}
        won = await asyncio.gather(
            first.update_delivery(expected=expected, **claims[0]),
            second.update_delivery(expected=expected, **claims[1]),
        )
        self.assertEqual(sum(won), 1)
        old_claim = claims[won.index(True)]["notification_claim"]
        stale = first if won[0] else second
        current = await PendingBaseSubmission.get("9001")
        self.assertTrue(await current.update_delivery(expected={}, review_published=True))
        self.assertTrue(await current.update_delivery(
            expected={"notification_claim": old_claim}, notification_claim="worker-retry",
            notification_claim_expires=20,
        ))
        self.assertFalse(await stale.update_delivery(
            expected={"notification_claim": old_claim}, notification_message_id="777",
        ))
        self.assertTrue(await current.update_delivery(
            expected={"notification_claim": "worker-retry"}, notification_message_id="888",
            notification_claim=None, notification_claim_expires=0,
        ))
        saved = await PendingBaseSubmission.get("9001")
        self.assertTrue(saved.resolution_delivery.review_published)
        self.assertEqual(saved.resolution_delivery.notification_message_id, "888")
        self.assertEqual(saved.resolution.phase, "rejected")
        self.assertEqual(saved.resolution.reason, "Test")
