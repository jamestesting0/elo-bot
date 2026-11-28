import time

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from elo_bot.config.emojis import TOKEN_EMOJI
from elo_bot.features.finals.persistence import transaction
from elo_bot.core.finals import FinalError
from elo_bot.db import Player
from elo_bot.db.token_models import TokenLedgerEntry, TokenWallet


async def initialize_wallet(user_id: str, session) -> TokenWallet:
    if await Player.get_pymongo_collection().find_one({"user_id": user_id}, {"_id": 1}, session=session) is None:
        raise FinalError("Register before using tokens.")
    collection = TokenWallet.get_pymongo_collection()
    row = await collection.find_one({"$or": [{"user_id": user_id}, {"identity_claims": user_id}]}, session=session)
    wallet = TokenWallet.model_validate(row) if row else TokenWallet(id=user_id, user_id=user_id,
                                                                   identity_claims=[user_id])
    if wallet.user_id != user_id:
        raise FinalError("This identity belongs to an existing wallet. A manager must resolve the account mapping.")
    receipt = await TokenLedgerEntry.get_pymongo_collection().find_one({"operation_key": f"grant:{wallet.id}"},
                                                                       session=session)
    if wallet.initialized and receipt:
        return wallet
    if not receipt and wallet.balance != 0:
        raise FinalError("Wallet initialization is incomplete. A manager must recover it before spending.")
    if not receipt:
        entry = TokenLedgerEntry(id=f"grant:{wallet.id}", operation_key=f"grant:{wallet.id}", wallet_id=wallet.id,
                                 actor_id=user_id, amount=5000, kind="grant", created_at=int(time.time()))
        await TokenLedgerEntry.get_pymongo_collection().insert_one(entry.model_dump(by_alias=True), session=session)
        wallet.balance += 5000
    wallet.initialized = True
    wallet.version += 1
    await collection.replace_one({"_id": wallet.id}, wallet.model_dump(by_alias=True), upsert=True, session=session)
    return wallet


async def ensure_wallet(user_id: str) -> TokenWallet:
    try:
        return await transaction(lambda session: initialize_wallet(user_id, session))
    except DuplicateKeyError:
        wallet = await TokenWallet.find_one({"user_id": user_id})
        receipt = await TokenLedgerEntry.find_one({"operation_key": f"grant:{wallet.id}"}) if wallet else None
        if wallet and wallet.initialized and receipt:
            return wallet
        raise


async def adjust_balance(user_id: str, amount: int, actor_id: str, operation_key: str) -> TokenWallet:
    """Add (positive) or remove (negative) tokens once per operation key; removal never creates debt."""
    wallet = await ensure_wallet(user_id)

    async def adjust(session):
        collection = TokenWallet.get_pymongo_collection()
        if await TokenLedgerEntry.get_pymongo_collection().find_one({"operation_key": operation_key}, session=session):
            return TokenWallet.model_validate(await collection.find_one({"_id": wallet.id}, session=session))
        query = {"_id": wallet.id, **({"balance": {"$gte": -amount}} if amount < 0 else {})}
        updated = await collection.find_one_and_update(query, {"$inc": {"balance": amount, "version": 1}},
                                                       return_document=ReturnDocument.AFTER, session=session)
        if updated is None:
            current = await collection.find_one({"_id": wallet.id}, session=session)
            raise FinalError(f"Only {max(current['balance'], 0):,} {TOKEN_EMOJI} are available to remove.")
        entry = TokenLedgerEntry(id=operation_key, operation_key=operation_key, wallet_id=wallet.id, actor_id=actor_id,
                                 amount=amount, kind="adjust", created_at=int(time.time()))
        await TokenLedgerEntry.get_pymongo_collection().insert_one(entry.model_dump(by_alias=True), session=session)
        return TokenWallet.model_validate(updated)

    return await transaction(adjust)


async def wallet_summary(wallet: TokenWallet) -> tuple[int, int]:
    return max(wallet.balance, 0), max(-wallet.balance, 0)


async def initialized_wallets(user_ids: list[str]) -> dict[str, TokenWallet]:
    wallets = await TokenWallet.find({"user_id": {"$in": user_ids}}).to_list()
    receipts = await TokenLedgerEntry.find({"operation_key": {
        "$in": [f"grant:{wallet.id}" for wallet in wallets]}}).to_list()
    granted = {entry.operation_key for entry in receipts}
    return {wallet.user_id: wallet for wallet in wallets if wallet.initialized and f"grant:{wallet.id}" in granted}


async def backfill_wallets() -> int:
    players = await Player.get_pymongo_collection().find({}, {"user_id": 1}).to_list()
    user_ids = [player["user_id"] for player in players]
    initialized = await initialized_wallets(user_ids)
    for user_id in user_ids:
        if user_id not in initialized:
            initialized[user_id] = await ensure_wallet(user_id)
    return len(user_ids)
