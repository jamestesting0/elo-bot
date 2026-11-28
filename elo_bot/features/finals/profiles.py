from pymongo import UpdateOne
from pymongo.asynchronous.client_session import AsyncClientSession

from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import EloFinal, Player
from elo_bot.db.final_models import FinalEditionStats, FinalMatchResult, FinalPlayerProfile
from elo_bot.db.token_models import TokenWallet


async def rebuild_profiles(final: EloFinal, session: AsyncClientSession) -> None:
    result_ids = [node.result_id for node in final.nodes.values() if node.result_id]
    results = await FinalMatchResult.get_pymongo_collection().find({"_id": {"$in": result_ids}},
                                                                   session=session).to_list()
    if not final.entrant_ids:
        return
    wallets = await TokenWallet.get_pymongo_collection().find(
        {"identity_claims": {"$in": final.entrant_ids}}, {"identity_claims": 1, "user_id": 1},
        session=session).to_list()
    wallets_by_claim = {claim: wallet for wallet in wallets for claim in wallet["identity_claims"]}
    writes = []
    players = Player.get_pymongo_collection()
    player_ids = {}
    for user in final.entrant_ids:
        stats = FinalEditionStats(season_number=final.season_number, revision=final.result_revision)
        stats.byes = sum(node.bye and node.winner == user for node in final.nodes.values())
        for row in results:
            result = FinalMatchResult.model_validate(row)
            snapshot = result.snapshot
            if user not in snapshot.contestants:
                continue
            if snapshot.outcome == "Forfeit":
                stats.forfeits += 1
                continue
            scores = snapshot.scores[user]
            stats.played += 1
            stats.district_count += len(FINAL_DISTRICTS)
            stats.stars += sum(get_stars(score) for score in scores)
            stats.destruction += sum(get_destruction(score) for score in scores)
            stats.wins += int(snapshot.winner == user)
            stats.losses += int(snapshot.winner is not None and snapshot.winner != user)
        if final.champion == user:
            stats.placement = "Champion"
        else:
            for node in reversed(list(final.nodes.values())):
                if node.winner and user in node.contestants and node.winner != user:
                    stats.placement = {"F1": "Runner-up", "SF1": "Semifinalist", "SF2": "Semifinalist"}.get(
                        node.id, "Quarterfinalist")
                    break
        wallet = wallets_by_claim.get(user)
        owner = wallet["user_id"] if wallet else user
        if owner not in player_ids:
            # Player.user_id is not unique; preserve the existing find_one selection.
            player = await players.find_one({"user_id": owner}, session=session)
            player_ids[owner] = str(player["_id"]) if player else None
        writes.append(UpdateOne({"user_id": owner}, {
            "$set": {f"editions.{final.id}": stats.model_dump()},
            "$setOnInsert": {"_id": wallet["_id"] if wallet else user, "user_id": owner,
                             "player_id": player_ids[owner] if player_ids[owner] is not None else user},
        }, upsert=True))
    await FinalPlayerProfile.get_pymongo_collection().bulk_write(writes, ordered=True, session=session)
