from collections.abc import Awaitable, Callable

from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern
from pymongo import IndexModel

from elo_bot.core.finals import FinalError
from elo_bot.db.final_models import FinalMatchResult, FinalPlayerProfile, FinalPrediction
from elo_bot.db.season_models import EloFinal
from elo_bot.db.token_models import (
    FinalBet, FinalBettingMarket, ParticipantStake, TokenAward, TokenItemUse, TokenLedgerEntry, TokenWallet,
)
from elo_bot.db.match_models import Match
from elo_bot.db.final_draft_models import FinalResultDraft
from elo_bot.db.final_invitation_models import FinalInvitation
from elo_bot.db.practice_retry_models import PracticeRetry

FINAL_DOCUMENT_MODELS = (FinalMatchResult, FinalPlayerProfile, FinalPrediction, FinalResultDraft, FinalInvitation,
                         TokenWallet, TokenLedgerEntry, FinalBettingMarket, FinalBet,
                         TokenItemUse, ParticipantStake, TokenAward, PracticeRetry)
_TRANSACTIONS_SUPPORTED = False


async def register_final_indexes() -> None:
    finals = EloFinal.get_pymongo_collection()
    # Retired: it also counted cancelled Finals, so a cancelled season could never be started again.
    if "final_season_unique" in await finals.index_information():
        await finals.drop_index("final_season_unique")
    for model in (EloFinal, *FINAL_DOCUMENT_MODELS):
        await model.get_pymongo_collection().create_indexes(model.Settings.indexes)
    uses = TokenItemUse.get_pymongo_collection()
    if "token_active_item_slot" in await uses.index_information():
        await uses.drop_index("token_active_item_slot")
    await Match.get_pymongo_collection().create_indexes([
        IndexModel([("final_id", 1), ("final_node_id", 1), ("final_contestant_revision", 1), ("final_attempt", 1)],
                   unique=True, partialFilterExpression={"format": "elo_final_seven"}, name="final_match_attempt"),
    ])


async def require_transactions() -> None:
    global _TRANSACTIONS_SUPPORTED
    if _TRANSACTIONS_SUPPORTED:
        return
    database = EloFinal.get_pymongo_collection().database
    hello = await database.command("hello")
    if not hello.get("setName") and hello.get("msg") != "isdbgrid":
        raise FinalError("Final results, predictions and tokens require a transaction-capable database.")
    _TRANSACTIONS_SUPPORTED = True


async def transaction[T](action: Callable[[AsyncClientSession], Awaitable[T]]) -> T:
    await require_transactions()
    client = EloFinal.get_pymongo_collection().database.client
    async with client.start_session() as session:
        return await session.with_transaction(action, read_concern=ReadConcern("snapshot"),
                                              write_concern=WriteConcern("majority"))
