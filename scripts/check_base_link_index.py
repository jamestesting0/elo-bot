"""Explicitly preflight/apply the BaseLayout link uniqueness constraint."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from pymongo import ASCENDING, AsyncMongoClient
from pymongo.errors import PyMongoError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elo_bot.config.settings import DATA_BASES  # noqa: E402
from elo_bot.db import BaseLayout, SERVER_STATE_ID, ServerState  # noqa: E402


INDEX_NAME = "link_1"
LINK_KEY = [("link", ASCENDING)]
MAX_SCAN_MS = 120_000
BLOCKED = {"conflicting_index", "unsupported_collection_collation", "invalid_links", "duplicate_links"}


def index_state(indexes: dict) -> str:
    compatible = False
    for name, spec in indexes.items():
        if name != INDEX_NAME and spec.get("key") != LINK_KEY:
            continue
        if (spec.get("key") != LINK_KEY or not spec.get("unique") or spec.get("sparse") or
                "partialFilterExpression" in spec or "expireAfterSeconds" in spec or
                spec.get("collation", {"locale": "simple"}) != {"locale": "simple"}):
            return "conflicting_index"
        compatible = True
    return "present" if compatible else "missing"


async def check_index(database, *, apply: bool = False) -> dict:
    collection = database[BaseLayout.Settings.name]
    # Report the independent startup requirement without seeding or changing any server state.
    singleton = await database[ServerState.Settings.name].find_one({"_id": SERVER_STATE_ID}, {"_id": 1})
    result = {"server_state_present": singleton is not None, "index": await inspect_index(collection)}
    if result["index"] != "missing":
        return result

    malformed = await collection.find_one(
        {"$expr": {"$ne": [{"$type": "$link"}, "string"]}}, {"_id": 1}, max_time_ms=MAX_SCAN_MS)
    if malformed is not None:
        result["index"] = "invalid_links"
        return result

    duplicate_groups = await collection.aggregate([
        {"$group": {"_id": "$link", "count": {"$sum": 1}}},
        {"$match": {"count": {"$gt": 1}}},
        {"$limit": 1},
    ], allowDiskUse=True, maxTimeMS=MAX_SCAN_MS)
    async with duplicate_groups:
        if await duplicate_groups.to_list(length=1):
            result["index"] = "duplicate_links"
            return result

    if apply:
        # This is the atomic guard against duplicates arriving after the advisory scan.
        # Never replace/drop an index, or delete/modify source documents.
        await collection.create_index(LINK_KEY, name=INDEX_NAME, unique=True)
        if await inspect_index(collection) != "present":
            raise RuntimeError("The requested constraint could not be verified.")
        result["index"] = "created"
    return result


async def inspect_index(collection) -> str:
    options = await collection.options()
    if options.get("collation", {"locale": "simple"}) != {"locale": "simple"}:
        return "unsupported_collection_collation"
    return index_state(await collection.index_information())


async def run(uri: str, database_name: str, *, apply: bool) -> int:
    try:
        async with AsyncMongoClient(uri, serverSelectionTimeoutMS=10_000) as client:
            result = await check_index(client[database_name], apply=apply)
    except (PyMongoError, RuntimeError, ValueError) as exc:
        # Mongo errors can include a base link or connection details. Do not echo them.
        print(json.dumps({"error": type(exc).__name__, "code": getattr(exc, "code", None),
                          "index": "not_verified"}))
        return 2
    print(json.dumps({"database": database_name, "apply": apply, **result}))
    return 2 if result["index"] in BLOCKED else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Exact database name to preflight")
    parser.add_argument("--apply", action="store_true", help="Create the index only after all checks pass")
    args = parser.parse_args()
    if args.apply and args.database not in DATA_BASES.values():
        parser.error("Apply requires an exact EloBot deployment database name (elo_bot or elo_beta).")
    uri = os.environ.get("MONGO_DB_URL")
    if not uri:
        parser.error("Set MONGO_DB_URL explicitly in this invocation's environment.")
    return asyncio.run(run(uri, args.database, apply=args.apply))


if __name__ == "__main__":
    sys.exit(main())
