import interactions as ipy
from pymongo import AsyncMongoClient, ReplaceOne

from elo_bot.discord import runtime
from elo_bot.config.settings import DATA_BASES
from elo_bot.db.timestamp_models import TIMESTAMP_POST_COLLECTION

_BATCH_SIZE = 500


async def backup_collection(src_db, dst_db, coll_name):
    src_coll = src_db[coll_name]
    dst_coll = dst_db[coll_name]

    src_ids = set()
    replacements = []
    async for doc in src_coll.find({}):
        doc_id = doc["_id"]
        src_ids.add(doc_id)
        replacements.append(ReplaceOne({"_id": doc_id}, doc, upsert=True))
        if len(replacements) == _BATCH_SIZE:
            await dst_coll.bulk_write(replacements, ordered=True)
            replacements = []
    if replacements:
        await dst_coll.bulk_write(replacements, ordered=True)

    stale_ids = []
    async for doc in dst_coll.find({}, {"_id": 1}).sort("_id"):
        if doc["_id"] not in src_ids:
            stale_ids.append(doc["_id"])
            if len(stale_ids) == _BATCH_SIZE:
                await dst_coll.delete_many({"_id": {"$in": stale_ids}})
                stale_ids = []
    if stale_ids:
        await dst_coll.delete_many({"_id": {"$in": stale_ids}})


async def sync_database(src_db, dst_db):
    collections = [
        name for name in await src_db.list_collection_names()
        if not name.startswith("system.") and name != TIMESTAMP_POST_COLLECTION
    ]

    for coll in collections:
        await backup_collection(src_db, dst_db, coll)


@ipy.Task.create(ipy.IntervalTrigger(hours=2))
async def backup_database1(client: AsyncMongoClient):
    await sync_database(client[DATA_BASES[runtime.VERSION]], client["elo_backup1"])


@ipy.Task.create(ipy.IntervalTrigger(hours=24))
async def backup_database2(client: AsyncMongoClient):
    await sync_database(client[DATA_BASES[runtime.VERSION]], client["elo_backup2"])
