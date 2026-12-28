import asyncio
import os
import time
from collections import defaultdict

import certifi
import coc
from beanie import init_beanie
from pymongo import AsyncMongoClient

from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK
from elo_bot.features.bases.fingerprints.service import FingerprintService
from elo_bot.features.finals.persistence import register_final_indexes
from elo_bot.app import root_callbacks
from elo_bot.discord import runtime
from elo_bot.app.backups import backup_database1, backup_database2, sync_database
from elo_bot.app.client import create_client
from elo_bot.app.events import on_raid_weekend_end
from elo_bot.app.extensions import EXTENSIONS
from elo_bot.config.emojis import configure_application_emojis
from elo_bot.config.settings import COC_API_EMAIL, COC_API_KEYS, COC_API_PASSWORD, DATA_BASES, MONGO_DB_URL
from elo_bot.db import (
    AUDIT_LOG_INDEXES,
    GIVEAWAY_INDEXES,
    OVERRIDE_CODE_INDEXES,
    AuditLogEntry,
    BaseExtractionRun,
    BaseFingerprintTask,
    BaseLayout,
    Clan,
    EloFinal,
    Giveaway,
    Helper,
    HelperTask,
    Match,
    OverrideCode,
    PendingBaseSubmission,
    Player,
    Queue,
    RecordedMatch,
    Season,
    ServerState,
    StickyMessage,
)
from elo_bot.db.chat_reset_models import CLAN_CHAT_RESET_INDEXES, ClanChatReset
from elo_bot.db.final_draft_models import FinalResultDraft
from elo_bot.db.final_invitation_models import FinalInvitation
from elo_bot.db.final_models import FinalMatchResult, FinalPlayerProfile, FinalPrediction
from elo_bot.db.fingerprint_models import BASE_FINGERPRINT_INDEXES, EXTRACTION_RUN_INDEXES, FINGERPRINT_TASK_INDEXES
from elo_bot.db.match_edit_models import MATCH_EDIT_DRAFT_INDEXES, MatchEditDraft
from elo_bot.db.player_models import HelperBasePool
from elo_bot.db.practice_retry_models import PracticeRetry
from elo_bot.db.sequential_models import SEQUENTIAL_RUN_INDEXES, HelperSequentialRun
from elo_bot.db.thread_cleanup_models import DeletedThreadCleanup
from elo_bot.db.timestamp_models import (
    TIMESTAMP_DRAFT_INDEXES, TIMESTAMP_POST_INDEXES, TimestampDraft, TimestampPost, TimestampPreference,
)
from elo_bot.db.token_models import (
    FinalBet, FinalBettingMarket, ParticipantStake, TokenAward, TokenItemUse, TokenLedgerEntry, TokenWallet,
)
from elo_bot.app.clash_client import PlayerNameCachingClient

BETA_SYNC_FROM_MAIN = False


async def main():
    start_time = time.time()

    try:
        print("➤ Logging into CoC API...")
        coc_start = time.time()
        coc_client = PlayerNameCachingClient(key_names=COC_API_KEYS[runtime.VERSION])
        coc_client.add_events(on_raid_weekend_end)
        await coc_client.login(COC_API_EMAIL, COC_API_PASSWORD)
        print(f"  ✓ CoC API login completed in {time.time() - coc_start:.2f}s")
    except coc.InvalidCredentials as error:
        exit(error)

    print("➤ Connecting to MongoDB...")
    db_start = time.time()
    db_client = AsyncMongoClient(
        MONGO_DB_URL,
        tls=True,
        tlsCAFile=certifi.where(),
        uuidRepresentation="standard",
        connectTimeoutMS=10000,
        serverSelectionTimeoutMS=10000
    )
    print(f"  ✓ MongoDB connection established in {time.time() - db_start:.2f}s")

    if runtime.VERSION == "beta" and BETA_SYNC_FROM_MAIN:
        print("➤ Syncing beta database from main...")
        sync_start = time.time()
        await sync_database(db_client[DATA_BASES["main"]], db_client[DATA_BASES["beta"]])
        print(f"  ✓ Beta database sync completed in {time.time() - sync_start:.2f}s")
    elif runtime.VERSION == "beta":
        print("➤ Beta database sync is disabled (`BETA_SYNC_FROM_MAIN=False`).")

    print("➤ Initializing Beanie...")
    beanie_start = time.time()
    await init_beanie(
        database=db_client.get_database(name=DATA_BASES[runtime.VERSION]),
        document_models=[
            Match,
            Clan,
            HelperTask,
            BaseLayout,
            HelperBasePool,
            Queue,
            Player,
            RecordedMatch,
            Season,
            EloFinal,
            Helper,
            ServerState,
            OverrideCode,
            PendingBaseSubmission,
            AuditLogEntry,
            Giveaway,
            StickyMessage,
            BaseExtractionRun,
            BaseFingerprintTask,
            FinalMatchResult,
            FinalPlayerProfile,
            FinalPrediction,
            FinalResultDraft,
            FinalInvitation,
            TokenWallet,
            TokenLedgerEntry,
            TokenItemUse,
            ParticipantStake,
            TokenAward,
            FinalBettingMarket,
            FinalBet,
            PracticeRetry,
            HelperSequentialRun,
            DeletedThreadCleanup,
            ClanChatReset,
            TimestampPreference,
            TimestampDraft,
            TimestampPost,
            MatchEditDraft,
        ],
        skip_indexes=True
    )
    await asyncio.gather(
        OverrideCode.get_pymongo_collection().create_indexes(OVERRIDE_CODE_INDEXES),
        register_final_indexes(),
        AuditLogEntry.get_pymongo_collection().create_indexes(AUDIT_LOG_INDEXES),
        Giveaway.get_pymongo_collection().create_indexes(GIVEAWAY_INDEXES),
        StickyMessage.get_pymongo_collection().create_index("channel_id"),
        StickyMessage.get_pymongo_collection().create_index("embed_type"),
        BaseLayout.get_pymongo_collection().create_indexes(BASE_FINGERPRINT_INDEXES),
        BaseLayout.get_pymongo_collection().create_index("previous_links"),
        BaseFingerprintTask.get_pymongo_collection().create_indexes(FINGERPRINT_TASK_INDEXES),
        BaseExtractionRun.get_pymongo_collection().create_indexes(EXTRACTION_RUN_INDEXES),
        HelperSequentialRun.get_pymongo_collection().create_indexes(SEQUENTIAL_RUN_INDEXES),
        ClanChatReset.get_pymongo_collection().create_indexes(CLAN_CHAT_RESET_INDEXES),
        TimestampDraft.get_pymongo_collection().create_indexes(TIMESTAMP_DRAFT_INDEXES),
        TimestampPost.get_pymongo_collection().create_indexes(TIMESTAMP_POST_INDEXES),
        MatchEditDraft.get_pymongo_collection().create_indexes(MATCH_EDIT_DRAFT_INDEXES),
    )
    await ServerState.current()
    if runtime.VERSION == "beta":
        await QUEUE_OPERATION_LOCK.enable()
    print(f"  ✓ Beanie initialized in {time.time() - beanie_start:.2f}s")

    # back up logic
    if runtime.VERSION == "main":
        print("➤ Starting backup tasks...")
        backup_start = time.time()
        initial_backup = asyncio.create_task(backup_database1(db_client))
        initial_backup.set_name("initial_backup_task")
        backup_database1.start(db_client)
        backup_database2.start(db_client)
        print(f"  ✓ Backup tasks started in {time.time() - backup_start:.2f}s")

    # bot fields
    runtime.bot.coc_client = coc_client
    runtime.bot.file_locks = defaultdict(asyncio.Lock)
    runtime.bot.coc_client_lock = asyncio.Lock()
    runtime.bot.match_id_choices = {}
    runtime.bot.builder_names = {}
    runtime.bot.base_fingerprints = FingerprintService(runtime.bot, DATA_BASES[runtime.VERSION])

    # load cogs
    print("➤ Loading cogs...")
    cogs_start = time.time()
    for extension in EXTENSIONS:
        runtime.bot.load_extension(extension)
    print(f"  ✓ Cogs loaded in {time.time() - cogs_start:.2f}s")

    print(f"➤ Total startup time: {time.time() - start_time:.2f}s")
    print("➤ Starting bot...")
    root_callbacks.register(runtime.bot)
    try:
        await runtime.bot.astart()
    finally:
        await runtime.bot.base_fingerprints.close()


def run(entry_file: str) -> None:
    version = "main" if "main" in os.path.basename(entry_file) else "beta"
    configure_application_emojis(version)
    create_client(version)
    asyncio.run(main())
