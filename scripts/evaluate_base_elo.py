import argparse
from collections import defaultdict
from itertools import combinations
import json
import os
from pathlib import Path
from time import time

import numpy as np
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from elo_bot.config.settings import DATA_BASES
from elo_bot.core.base_elo import LAYOUT_PENALTY, SHRINKAGE, fit_effects
from elo_bot.core.base_review import TIERS
from elo_bot.core.performance import valid_defense
from elo_bot.db import BaseLayout, Match, RecordedMatch, Season
from elo_bot.features.bases.layouts.queries import MIN_RANKED_BASE_DEFENSES


def observations(db, session, start, end):
    pending = set()
    for match in db[Match.Settings.name].find(
        {"result_operation.completed": False}, {"result_operation.key": 1}, session=session,
    ):
        pending.add(match["result_operation"]["key"])
    public = {row["_id"]: row["district"] for row in db[BaseLayout.Settings.name].find(
        {"quality": {"$in": list(TIERS)}}, {"district": 1}, session=session,
    )}
    windows = list(db[Season.Settings.name].find({}, {"start": 1, "end": 1, "season_number": 1},
                                                session=session).sort("season_number", 1))
    last = windows[-1] if windows else {"season_number": 0, "end": 0}
    windows.append({"season_number": last["season_number"] + 1, "start": last["end"], "end": end})
    rows = []
    for match in db[RecordedMatch.Settings.name].find(
        {"time": {"$gte": start, "$lt": end}}, {"players": 1, "time": 1}, session=session,
    ):
        for user, player in match["players"].items():
            for district, score in (player.get("districts") or {}).items():
                layout = score.get("layout_id")
                key = score.get("defense_key")
                at = score.get("defended_at")
                if (not key or key.partition(":")[0] in pending or public.get(layout) != district
                        or at is None or not start <= at < end or score.get("base_quality") not in TIERS
                        or not valid_defense(score["stars"], score["destruction"])):
                    continue
                periods = [w["season_number"] for w in windows if w["start"] <= at < w["end"]]
                if len(periods) == 1:
                    rows.append((at, user, periods[0], district, str(layout), score["base_quality"], score["stars"],
                                 player.get("matched_elo"), player.get("highest_elo_at_match")))
    first = {}
    for row in sorted(rows, key=lambda x: x[0]):
        first.setdefault((row[1], row[2], row[4]), row)
    return list(first.values())


def fit(rows, feature, carry, *, layout_penalty=SHRINKAGE, calibrated=False):
    def codes(values):
        labels, ids = np.unique(values, return_inverse=True)
        return labels, ids

    districts, d = codes([r[3] for r in rows])
    layouts, b = codes([r[4] for r in rows])
    attackers, a = codes([r[1] for r in rows])
    seasons, p = codes([f"{r[1]}:{r[2]}" for r in rows])
    y = np.array([r[6] for r in rows], dtype=float)
    if feature is None:
        layout_districts = np.empty(len(layouts), dtype=np.intp)
        layout_districts[b] = d
        effects = fit_effects(layout_districts, b, p, y, attackers=a if carry else None,
                              layout_penalty=layout_penalty)
        if calibrated:
            effects = effects.calibrated()
        return {"feature": None, "center": 0., "slope": 0., "districts": dict(zip(districts, effects.district)),
                "layouts": dict(zip(layouts, effects.layout)), "seasonal": dict(zip(seasons, effects.seasonal)),
                "career": dict(zip(attackers, effects.career))}
    z = np.zeros(len(rows))
    center = 0.
    known = np.array([r[feature] is not None for r in rows])
    if known.any():
        values = np.array([r[feature] for r in rows], dtype=float)
        center = float(values[known].mean())
        z[known] = (values[known] - center) / 100
    slope = 0.
    offsets = np.zeros(len(layouts))
    skill = np.zeros(len(seasons))
    career = np.zeros(len(attackers))
    for _ in range(90):
        old = offsets
        means = np.bincount(d, y - offsets[b] - skill[p] - career[a] - slope * z) / np.bincount(d)
        residual = y - means[d]
        if z.any():
            slope = max(0., float(z @ (residual - offsets[b] - skill[p] - career[a]) / (z @ z)))
        residual -= slope * z
        if carry:
            career = np.bincount(a, residual - offsets[b] - skill[p]) / (np.bincount(a) + SHRINKAGE)
        skill = np.bincount(p, residual - offsets[b] - career[a]) / (np.bincount(p) + SHRINKAGE)
        offsets = np.bincount(b, residual - skill[p] - career[a]) / (np.bincount(b) + layout_penalty)
        if np.max(np.abs(old - offsets)) < 1e-9:
            break
    return {"feature": feature, "center": center, "slope": slope, "districts": dict(zip(districts, means)),
            "layouts": dict(zip(layouts, offsets)), "seasonal": dict(zip(seasons, skill)),
            "career": dict(zip(attackers, career))}


def freeze(rows, database, cutoff):
    if not rows:
        raise ValueError("No linked defenses yet. Collect completed results before freezing a comparison.")
    seen = defaultdict(set)
    for _, user, _, _, layout, *_ in rows:
        seen[layout].add(user)
    models = {}
    for carry in (False, True):
        for feature, name in [(None, "history"), (7, "matched"), (8, "peak")]:
            models[("carry_" if carry else "") + name] = fit(rows, feature, carry)
    models["carry_history_5"] = fit(rows, None, True, layout_penalty=LAYOUT_PENALTY)
    models["calibrated_history"] = fit(rows, None, True, layout_penalty=LAYOUT_PENALTY, calibrated=True)
    return {"database": database, "cutoff": cutoff, "training": len(rows),
            "seen": {layout: sorted(users) for layout, users in seen.items()}, "models": models}


def evaluate(snapshot, rows):
    groups = defaultdict(list)
    seen = snapshot["seen"]
    for row in rows:
        _, user, season, district, layout, quality, _, matched, peak = row
        if (matched is None or peak is None or layout not in seen or user in seen[layout]
                or len(seen[layout]) < MIN_RANKED_BASE_DEFENSES):
            continue
        groups[user, season, district, quality].append(row)
    results = {}
    for name, model in snapshot["models"].items():
        squared = []
        pairs = []
        for (user, season, district, _), group in groups.items():
            for row in group:
                predicted = (model["districts"][district] + model["layouts"][row[4]]
                             + model["seasonal"].get(f"{user}:{season}", 0) + model["career"].get(user, 0))
                if model["feature"] is not None:
                    predicted += model["slope"] * (row[model["feature"]] - model["center"]) / 100
                squared.append((min(3, max(0, predicted)) - row[6]) ** 2)
            for left, right in combinations(group, 2):
                if left[6] != right[6]:
                    diff = model["layouts"][left[4]] - model["layouts"][right[4]]
                    pairs.append(((1 + np.sign(diff * (left[6] - right[6]))) / 2, 1 / (len(group) - 1)))
        accuracy = None
        if pairs:
            credits, weights = zip(*pairs, strict=True)
            accuracy = float(np.average(credits, weights=weights))
        results[name] = {"attacks": len(squared), "pairs": len(pairs),
                         "rmse": float(np.sqrt(np.mean(squared))) if squared else None,
                         "accuracy": accuracy}
    return results


def main():
    parser = argparse.ArgumentParser(description="Freeze or compare Base Elo models on linked defenses.")
    parser.add_argument("--database", required=True, choices=list(DATA_BASES.values()))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--freeze", type=Path)
    mode.add_argument("--score", type=Path)
    args = parser.parse_args()
    if not os.getenv("MONGO_DB_URL"):
        parser.error("Set MONGO_DB_URL in the environment.")
    snapshot = json.loads(args.score.read_text()) if args.score else None
    if snapshot and snapshot["database"] != args.database:
        parser.error("Use a snapshot from this deployment.")
    cutoff = int(time())
    with MongoClient(os.environ["MONGO_DB_URL"], serverSelectionTimeoutMS=10000) as client:
        with client.start_session(snapshot=True) as session:
            rows = observations(client[args.database], session, snapshot["cutoff"] if snapshot else 0, cutoff)
    if args.freeze:
        if not rows:
            parser.error("No linked defenses yet. Collect completed results before freezing a comparison.")
        snapshot = freeze(rows, args.database, cutoff)
        with os.fdopen(os.open(args.freeze, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
            json.dump(snapshot, out)
        print(json.dumps({"training": len(rows), "cutoff": cutoff}))
    else:
        print(json.dumps(evaluate(snapshot, rows), indent=2))


if __name__ == "__main__":
    try:
        main()
    except PyMongoError as error:
        raise SystemExit(type(error).__name__) from None
