from dataclasses import dataclass
from time import time

from pymongo import UpdateOne
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.db import BaseLayout, Match
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.db.match_models import HelperBaseAssignment
from elo_bot.features.finals.persistence import transaction


def helper_assignment(match: Match, defender: int, slot: int) -> HelperBaseAssignment | None:
    base = match.participants[defender].bases[slot]
    if base and base.base_quality:
        assignment = getattr(match, "normal_helper_assignments", {}).get(f"{defender}:{slot}")
        if isinstance(assignment, HelperBaseAssignment) and assignment.link == base.link:
            return assignment
    return None


def attack_time(record: list | tuple) -> float:
    value = record[3] if len(record) >= 4 else None
    return value if isinstance(value, (float, int)) and not isinstance(value, bool) and value > 0 else 0


async def final_base_history(
        player_id: str, *, session: AsyncClientSession | None = None,
) -> tuple[dict[str, float], dict[str, int]]:
    hits: dict[str, float] = {}
    usage: dict[str, int] = {}
    history = await FinalMatchResult.find(
        {"snapshot.contestants": player_id, "snapshot.outcome": "Played"}, session=session,
    ).to_list()
    seen_attempts = set()
    for result in history:
        attempt = (result.final_id, result.node_id, result.contestant_revision, result.attempt)
        if attempt in seen_attempts:
            continue
        seen_attempts.add(attempt)
        for owner, links in result.bases.items():
            if owner != player_id:
                for link in filter(None, links):
                    hits[link] = max(hits.get(link, 0), result.created_at)
                    usage[link] = usage.get(link, 0) + 1
    return hits, usage


@dataclass(frozen=True, slots=True)
class HelperBaseHandoff:
    match: Match
    attackers: tuple[int, ...]
    district: str | None = None

    async def record_attempt(self) -> None:
        if not getattr(self.match, "normal_helper_assignments", None):
            return
        assignments = {}
        for attacker in self.attackers:
            defender = 1 - attacker
            for slot, district in enumerate(self.match.final_districts):
                if self.district is not None and self.district != district:
                    continue
                if assignment := helper_assignment(self.match, defender, slot):
                    assignments[defender, slot] = assignment
        if not assignments:
            return

        attempted_at = time()
        participants = [p.user_id for p in self.match.participants]

        async def record(session: AsyncClientSession) -> None:
            current = await Match.get(self.match.id, session=session)
            if (current is None or current.final_districts != self.match.final_districts
                    or [p.user_id for p in current.participants] != participants):
                return

            receipts = {}
            exposures = []
            for (defender, slot), expected in assignments.items():
                assignment = helper_assignment(current, defender, slot)
                if assignment is None or assignment.first_handoff_attempt_at is not None:
                    continue
                if (assignment.layout_id, assignment.link, assignment.assigned_at) != (
                    expected.layout_id, expected.link, expected.assigned_at,
                ):
                    continue
                receipts[f"normal_helper_assignments.{defender}:{slot}.first_handoff_attempt_at"] = attempted_at
                user = participants[1 - defender]
                exposures.append(UpdateOne({"_id": assignment.layout_id}, {
                    "$max": {f"normal_helper_handoffs.{user}": attempted_at},
                }))
            if receipts:
                await Match.get_pymongo_collection().update_one(
                    {"_id": current.id}, {"$set": receipts}, session=session,
                )
                await BaseLayout.get_pymongo_collection().bulk_write(exposures, session=session)

        await transaction(record)
