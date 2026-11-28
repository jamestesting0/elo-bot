import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId
from pymongo import UpdateOne
from pymongo.errors import PyMongoError

from elo_bot.core.finals import FinalError
from elo_bot.features.finals import persistence, predictions
from elo_bot.features.tokens import wallets


class TestFinalPersistenceOptimizations(unittest.IsolatedAsyncioTestCase):
    async def test_transaction_probe_caches_success_but_not_failed_checks(self):
        command = AsyncMock(side_effect=[PyMongoError("unavailable"), {}, {"msg": "isdbgrid"}])
        collection = SimpleNamespace(database=SimpleNamespace(command=command))
        with patch.object(persistence, "_TRANSACTIONS_SUPPORTED", False), \
                patch.object(persistence.EloFinal, "get_pymongo_collection", return_value=collection):
            with self.assertRaises(PyMongoError):
                await persistence.require_transactions()
            with self.assertRaises(FinalError):
                await persistence.require_transactions()
            await persistence.require_transactions()
            await persistence.require_transactions()

        self.assertEqual(command.await_count, 3)

    async def test_backfill_skips_only_initialized_wallets_with_owner_grant_receipts(self):
        users = ["verified", "missing", "uninitialized", "no-receipt", "old-claim"]
        players = MagicMock()
        players.find.return_value.to_list = AsyncMock(return_value=[{"user_id": user} for user in users])
        wallet_rows = [
            SimpleNamespace(id="migrated", user_id="verified", initialized=True),
            SimpleNamespace(id="uninitialized", user_id="uninitialized", initialized=False),
            SimpleNamespace(id="no-receipt", user_id="no-receipt", initialized=True),
        ]
        receipts = [SimpleNamespace(operation_key=f"grant:{key}") for key in ("migrated", "uninitialized")]
        ensure = AsyncMock()
        with patch.object(wallets.Player, "get_pymongo_collection", return_value=players), \
                patch.object(wallets.TokenWallet, "find", return_value=SimpleNamespace(to_list=AsyncMock(return_value=wallet_rows))) as find, \
                patch.object(wallets.TokenLedgerEntry, "find", return_value=SimpleNamespace(to_list=AsyncMock(return_value=receipts))), \
                patch.object(wallets, "ensure_wallet", ensure):
            self.assertEqual(await wallets.backfill_wallets(), 5)

        players.find.assert_called_once_with({}, {"user_id": 1})
        find.assert_called_once_with({"user_id": {"$in": users}})
        self.assertEqual([attempt.args[0] for attempt in ensure.await_args_list], users[1:])

    async def test_rescore_sends_one_ordered_bulk_with_updated_scores_in_existing_session(self):
        final = SimpleNamespace(id=ObjectId(), result_revision=4, nodes={
            "QF1": SimpleNamespace(id="QF1", winner="1", bye=False, outcome="Played", result_id="r1"),
            "QF2": SimpleNamespace(id="QF2", winner="2", bye=False, outcome="Forfeit", result_id="r2"),
        })
        session = MagicMock()
        collection = MagicMock(bulk_write=AsyncMock())
        collection.find.return_value.to_list = AsyncMock(return_value=[
            {"_id": "first", "submitted": {"QF1": "1", "QF2": "2"}},
            {"_id": "second", "submitted": {"QF1": "3"}},
        ])
        with patch.object(predictions.FinalPrediction, "get_pymongo_collection", return_value=collection):
            await predictions.rescore_predictions(final, session)

        collection.bulk_write.assert_awaited_once_with([
            UpdateOne({"_id": "first"}, {"$set": {
                "correct": {"QF1": True}, "eligible": 1, "points": 1, "scoring_revision": 4,
            }}),
            UpdateOne({"_id": "second"}, {"$set": {
                "correct": {"QF1": False}, "eligible": 1, "points": 0, "scoring_revision": 4,
            }}),
        ], ordered=True, session=session)
