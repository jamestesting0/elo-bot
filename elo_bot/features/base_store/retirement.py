"""Recover publication after a committed raid-expiry release."""
import logging

import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.db import Match
from elo_bot.db.match_models import BaseStoreRetirement
from elo_bot.discord.message_edits import MessageEditUnconfirmed
from elo_bot.features.base_store.legacy import resolve_stored_base_message_ids
from elo_bot.features.base_store.messages import StoredBaseMessageRetirement, retire_stored_base_message


async def release_expired_store(bot: ipy.Client | None, match: Match, index: int) -> bool:
    message_ids = await resolve_stored_base_message_ids(bot, match, index)
    if message_ids is None:
        return False
    store = match.participants[index].base_store
    reservation_id = store.reservation_id if store and store.is_live else None
    retirements = tuple(BaseStoreRetirement(message_id=mid, reservation_id=reservation_id) for mid in message_ids)
    for retirement in retirements:
        await retire_stored_base_message(
            bot, StoredBaseMessageRetirement(match.thread, retirement.message_id, "releasing"),
        )
    if not await match.clear_base_store(
        index, reset_stored_flag=True, **({"retirements": retirements} if retirements else {}),
    ):
        return False
    if bot is not None:
        for retirement in retirements:
            await _retry(bot, match, retirement)
    return True


async def retry_expired_store_messages(bot: ipy.Client | None, match: Match) -> None:
    if bot is None:
        return
    for retirement in tuple(match.base_store_retirements.values()):
        await _retry(bot, match, retirement)


async def _retry(bot: ipy.Client, match: Match, retirement: BaseStoreRetirement) -> None:
    path = f"base_store_retirements.{retirement.message_id}"
    condition = {"_id": match.id, "thread": match.thread, path: retirement.model_dump()}
    try:
        current = await Match.find_one(condition)
        if current is None:
            return
        different_owner = any(
            store.message_id == retirement.message_id
            and (not store.is_live or store.reservation_id != retirement.reservation_id)
            for participant in current.participants if (store := participant.base_store) is not None
        )
        if not different_owner:
            try:
                await retire_stored_base_message(
                    bot, StoredBaseMessageRetirement(
                        current.thread, retirement.message_id, "raid_weekend_ended", retirement.reservation_id,
                    ), require_confirmation=True,
                )
            except ipy.errors.HTTPException as error:
                if error.status == 429 or error.status >= 500:
                    raise
                # Discord refused this edit (for example Forbidden), so repeating it cannot succeed.
                logging.exception("Discord refused stored base expiry message %s for match %s; not retrying",
                                  retirement.message_id, match.token)
        await Match.get_pymongo_collection().update_one(condition, {"$unset": {path: ""}})
    except (ipy.errors.HTTPException, MessageEditUnconfirmed, PyMongoError):
        logging.exception("Stored base expiry message %s remains pending for match %s",
                          retirement.message_id, match.token)
