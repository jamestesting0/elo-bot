from time import time

from elo_bot.db.player_models import TierChange


def placement_update(query: dict, fields: dict, quality: str, revision: int) -> tuple[dict, dict]:
    """Bind the metadata write to the placement the manager saw, including a return to the same tier."""
    update = {"$set": fields}
    if "quality" in fields:
        query = {**query, "quality": quality, f"tier_history.{revision}": {"$exists": False}}
        if fields["quality"] != quality:
            change = TierChange(previous=quality, quality=fields["quality"], at=time())
            update["$push"] = {"tier_history": change.model_dump(exclude_none=True)}
            update["$unset"] = {"declined_target": "", "declined_by": "", "declined_at": ""}
    return query, update
