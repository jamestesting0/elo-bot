import time
from dataclasses import dataclass
from hashlib import sha256

from beanie import PydanticObjectId
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.features.finals.bracket import advance_nodes, require_pairing_ready
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.finals.matches import require_current_match
from elo_bot.features.finals.profiles import rebuild_profiles
from elo_bot.features.finals.predictions import rescore_predictions
from elo_bot.core.finals import FinalError, Outcome
from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import EloFinal, Match, HelperHistory
from elo_bot.db.sequential_models import HelperSequentialRun
from elo_bot.db.final_models import FinalHelperCredit, FinalMatchResult, FinalResultOperation, FinalResultSnapshot
from elo_bot.db.season_models import FinalResultProgress
from elo_bot.features.finals.lifecycle import ongoing_final
from elo_bot.features.tokens.stakes import final_stake_outcome, reconcile_stake


@dataclass(frozen=True, slots=True)
class FinalResultSubmission:
    final_id: PydanticObjectId
    node_id: str
    actor_id: str
    operation_key: str
    expected_version: int
    contestant_revision: int
    attempt: int
    scores: dict[str, list[str]]
    winner: str | None = None
    outcome: Outcome = "Played"
    reason: str | None = None
    replay_revision: int | None = None


def score_winner(contestants: list[str], scores: dict[str, list[str]]) -> str | None:
    totals = [(sum(get_stars(score) for score in scores[user]),
               sum(get_destruction(score) for score in scores[user])) for user in contestants]
    if totals[0] == totals[1]:
        return None
    return contestants[0] if totals[0] > totals[1] else contestants[1]


def submission_snapshot(final: EloFinal, request: FinalResultSubmission) -> FinalResultSnapshot:
    node = final.nodes.get(request.node_id)
    if node is None or node.bye or not all(node.contestants):
        raise FinalError("This match has no playable pairing.")
    if (node.result_version != request.expected_version or node.contestant_revision != request.contestant_revision
            or node.attempt != request.attempt):
        raise FinalError("The match changed. Open its current result form.")
    if final.state in {"CANCELLING", "CANCELLED"} or final.repair_pending:
        raise FinalError("Final updates are pending. Ask a manager to run `/final recover` before submitting the result.")
    if final.prediction_state == "OPEN":
        raise FinalError("Predictions are still open. Ask a manager to close them before submitting the result.")
    if node.result_id is None:
        require_pairing_ready(final, node.id)
    if (node.result_id is not None or request.outcome == "Forfeit") and not request.reason:
        raise FinalError("Enter a reason for a correction or forfeit.")
    if request.outcome == "Played" and request.winner is not None:
        raise FinalError("A played result takes its winner from the scores. Choose a winner only for a forfeit.")
    contestants = [user for user in node.contestants if user is not None]
    # Validates the scores before they are totalled.
    FinalResultSnapshot(contestants=contestants, scores=request.scores, winner=request.winner, outcome=request.outcome)
    winner = score_winner(contestants, request.scores) if request.outcome == "Played" else request.winner
    if winner is None:
        # Staff break a tie by replaying a district, so only decided scores can be recorded.
        raise FinalError("The scores are tied. Replay a district to break the tie, then submit the result.")
    return FinalResultSnapshot(contestants=contestants, scores=request.scores, winner=winner, outcome=request.outcome)


async def submit_result(request: FinalResultSubmission, *, session: AsyncClientSession | None = None) -> FinalMatchResult:
    async def commit(session):
        collection = EloFinal.get_pymongo_collection()
        final = await ongoing_final(request.final_id, session=session)
        node = final.nodes.get(request.node_id)
        if node is None or node.bye or not all(node.contestants):
            raise FinalError("This match has no playable pairing.")
        existing = await FinalMatchResult.get_pymongo_collection().find_one(
            {"operation_key": request.operation_key}, session=session)
        if existing:
            result = FinalMatchResult.model_validate(existing)
            if (result.final_id != str(final.id) or result.node_id != node.id or result.snapshot.scores != request.scores
                    or result.contestant_revision != request.contestant_revision or result.attempt != request.attempt
                    or result.actor_id != request.actor_id or result.snapshot.outcome != request.outcome
                    or result.reason != request.reason or node.result_id != result.id
                    or request.winner is not None and request.winner != result.snapshot.winner):
                raise FinalError("This submission is superseded or belongs to another action. Refresh the result.")
            return result
        snapshot = submission_snapshot(final, request)
        contestants, winner = snapshot.contestants, snapshot.winner
        previous = await FinalMatchResult.get_pymongo_collection().find_one({"_id": node.result_id}, session=session) \
            if node.result_id else None
        prior = FinalMatchResult.model_validate(previous) if previous else None
        if prior and (prior.final_id != str(final.id) or prior.node_id != node.id
                      or prior.contestant_revision != node.contestant_revision or prior.attempt != node.attempt
                      or prior.snapshot.contestants != snapshot.contestants):
            raise FinalError("The earlier official result belongs to another pairing or attempt.")
        source_row = await Match.get_pymongo_collection().find_one({"_id": node.match_id}, session=session) \
            if node.match_id else None
        source = Match.model_validate(source_row) if source_row else None
        if source:
            require_current_match(final, source)
            if source.final_replay_run_id is not None:
                raise FinalError("Wait for the district replay to finish before confirming the result.")
            if await HelperSequentialRun.get_pymongo_collection().find_one(
                {"match_id": source.id, "$or": [{"open": True}, {"terminal_cleanup": {"$ne": None}}]},
                {"_id": 1}, session=session,
            ):
                raise FinalError("Wait for Helper hosting and cleanup to finish before confirming the result.")
            if request.replay_revision is not None and source.final_replay_revision != request.replay_revision:
                raise FinalError("Replay changed the scores. Open **Submit Result** again.")
        if snapshot.outcome == "Played":
            if prior and prior.snapshot.outcome == "Played":
                snapshot.scheduled_times = list(prior.snapshot.scheduled_times)
                snapshot.actual_started_at = prior.snapshot.actual_started_at
            else:
                if source is None:
                    raise FinalError("Start this round before recording a played result.")
                snapshot.scheduled_times = list(node.scheduled_times)
                snapshot.actual_started_at = source.final_started_at
        version = node.result_version + 1
        result = FinalMatchResult(
            id=f"{final.id}:{node.id}:{version}", final_id=str(final.id), season_number=final.season_number,
            node_id=node.id, contestant_revision=node.contestant_revision, attempt=node.attempt, version=version,
            operation_key=request.operation_key, actor_id=request.actor_id, reason=request.reason,
            previous_id=node.result_id, created_at=int(time.time()), snapshot=snapshot,
            source_match_id=str(source.id) if source else prior.source_match_id if prior else (
                str(node.match_id) if node.match_id else None),
            source_token=source.token if source else None, source_thread=source.thread if source else node.thread_id,
            stream_archive=prior.stream_archive if prior and source is None else None,
            bases={participant.user_id: [base.link if base else None for base in participant.bases]
                   for participant in source.participants} if source else {},
        )
        if source:
            ids = [participant.user_id for participant in source.participants]
            if not source.is_war and source.hosts[0] and (source.matched_time or source.times[0]):
                result.helper_credits.append(FinalHelperCredit(user_id=source.hosts[0],
                    receipt=f"result:{source.id}:host:live", points=3,
                    history=HelperHistory(time=int(source.matched_time or source.times[0]), player1=ids[0], player2=ids[1])))
            elif source.is_war:
                for side, user in enumerate(ids):
                    if source.hosts[side] and source.times[side]:
                        result.helper_credits.append(FinalHelperCredit(user_id=source.hosts[side],
                            receipt=f"result:{source.id}:host:{side}", points=0.5,
                            history=HelperHistory(time=int(source.times[side]), player1=user, player2=None)))
                    if request.outcome == "Played" and source.submitters[side]:
                        result.helper_credits.append(FinalHelperCredit(user_id=str(source.submitters[side]),
                            receipt=f"result:{source.id}:submitter:{side}", points=0.5))
        await FinalMatchResult.get_pymongo_collection().insert_one(result.model_dump(by_alias=True), session=session)
        old_nodes = {key: value.model_copy(deep=True) for key, value in final.nodes.items()}
        node.result_id, node.result_version, node.winner, node.outcome = result.id, version, winner, request.outcome
        node.state = "DECIDED"
        changed = advance_nodes(final.nodes)
        for node_id in changed:
            old = old_nodes[node_id]
            if old.match_id:
                await Match.get_pymongo_collection().update_one({"_id": old.match_id},
                    {"$set": {"final_superseded": True}}, session=session)
            old_source = str(old.match_id) if old.match_id else None
            if old_source is None and old.result_id:
                old_result = await FinalMatchResult.get(old.result_id, session=session)
                old_source = old_result.source_match_id if old_result else None
            if old_source:
                await reconcile_stake(old_source, official_outcome=("superseded", None), session=session)
        final.champion = final.nodes["F1"].winner
        final.result_revision += 1
        final.predictions_scoring_revision = final.result_revision
        final.revision += 1
        final.repair_pending = True
        final.repair_nodes = list(dict.fromkeys([node.id, *changed]))
        final.publication_pending = True
        final.result_progress[result.id.replace(".", "_")] = FinalResultProgress()
        await collection.replace_one({"_id": final.id}, final.model_dump(by_alias=True), session=session)
        await rebuild_profiles(final, session)
        await rescore_predictions(final, session)
        if source:
            operation = FinalResultOperation(operation_key=request.operation_key, result_id=result.id, version=version,
                                             before=FinalResultSnapshot.model_validate(previous["snapshot"]) if previous else None,
                                             after=snapshot)
            updates = {"final_result_id": result.id, "final_result_operation": operation.model_dump()}
            for side, participant in enumerate(source.participants):
                updates[f"participants.{side}.result"] = snapshot.scores[participant.user_id]
            await Match.get_pymongo_collection().update_one({"_id": source.id}, {"$set": updates}, session=session)
        if result.source_match_id and (source is None or source.match_stake_enabled):
            await reconcile_stake(result.source_match_id, official_outcome=final_stake_outcome(result), session=session)
        return result

    return await commit(session) if session is not None else await transaction(commit)


def automatic_operation_key(source: Match, scores: dict[str, list[str]]) -> str:
    digest = sha256(repr(sorted(scores.items())).encode()).hexdigest()
    return f"final-auto:{source.id}:{source.final_contestant_revision}:{source.final_attempt}:{digest}"
