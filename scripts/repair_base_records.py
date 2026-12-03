"""Report impossible attack scores; with --apply remove them from base defense records.

Recorded matches are only reported: their scores produced Elo changes, so a fix is a manual decision.
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from pymongo import AsyncMongoClient
from pymongo.errors import PyMongoError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from elo_bot.config.settings import DATA_BASES  # noqa: E402
from elo_bot.db import BaseLayout, RecordedMatch  # noqa: E402


def is_valid_score(stars, destruction) -> bool:
    return (isinstance(stars, int) and not isinstance(stars, bool) and 0 <= stars <= 3
            and isinstance(destruction, (int, float)) and not isinstance(destruction, bool)
            and 0 <= destruction <= 100)


def is_valid_record(record) -> bool:
    """A record is [attacker, stars, destruction] plus the attack time on newer records."""
    return isinstance(record, list) and len(record) >= 3 and is_valid_score(record[1], record[2])


async def recorded_match_problems(database) -> list[dict]:
    """District scores outside 0–3 stars and 0–100% destruction in recorded matches (read only)."""
    problems = []
    async for match in database[RecordedMatch.Settings.name].find({}, {"id": 1, "players": 1}):
        for side, stats in enumerate((match.get("players") or {}).values()):
            for district, score in (stats.get("districts") or {}).items():
                if not is_valid_score(score.get("stars"), score.get("destruction")):
                    problems.append({"match_id": match.get("id"), "player": side + 1, "district": district,
                                     "values": [score.get("stars"), score.get("destruction")]})
    return problems


async def repair_records(database, *, apply: bool = False) -> dict:
    collection = database[BaseLayout.Settings.name]
    bases, removed, skipped = [], 0, []
    async for base in collection.find({}, {"district": 1, "records": 1}):
        records = base.get("records") or []
        invalid = [(index, record) for index, record in enumerate(records) if not is_valid_record(record)]
        if not invalid:
            continue
        # Attacker IDs stay out of the report; stars and destruction are what was wrong.
        bases.append({
            "base_id": str(base["_id"]), "district": base.get("district"), "entries": len(records),
            "invalid": [{"index": index, "values": record[1:3] if isinstance(record, list) else record}
                        for index, record in invalid],
        })
        if apply:
            kept = [record for record in records if is_valid_record(record)]
            # Only the records read above are replaced; a base that changed meanwhile is left for a rerun.
            result = await collection.update_one({"_id": base["_id"], "records": records}, {"$set": {"records": kept}})
            if result.modified_count:
                removed += len(invalid)
            else:
                skipped.append(str(base["_id"]))
    return {"bases": bases, "invalid_records": sum(len(base["invalid"]) for base in bases),
            "removed_records": removed, "changed_during_run": skipped,
            "recorded_match_scores": await recorded_match_problems(database)}


async def run(uri: str, database_name: str, *, apply: bool) -> int:
    try:
        async with AsyncMongoClient(uri, serverSelectionTimeoutMS=10_000) as client:
            result = await repair_records(client[database_name], apply=apply)
    except PyMongoError as exc:
        # Mongo errors can include connection details. Do not echo them.
        print(json.dumps({"error": type(exc).__name__, "code": getattr(exc, "code", None)}))
        return 2
    print(json.dumps({"database": database_name, "apply": apply, **result}, indent=2))
    return 1 if result["changed_during_run"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Exact database name to check")
    parser.add_argument("--apply", action="store_true", help="Remove the impossible records")
    args = parser.parse_args()
    if args.apply and args.database not in DATA_BASES.values():
        parser.error("Apply requires an exact EloBot deployment database name (elo_bot or elo_beta).")
    uri = os.environ.get("MONGO_DB_URL")
    if not uri:
        parser.error("Set MONGO_DB_URL explicitly in this invocation's environment.")
    return asyncio.run(run(uri, args.database, apply=args.apply))


if __name__ == "__main__":
    sys.exit(main())
