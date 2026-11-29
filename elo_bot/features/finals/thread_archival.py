import asyncio
import logging
import time
from dataclasses import dataclass
from weakref import WeakValueDictionary

import interactions as ipy
from aiohttp import ClientError
from beanie import PydanticObjectId

from elo_bot.db import EloFinal, Match
from elo_bot.discord.channels import ChannelLookupUnverified, fetch_existing_channel

_ARCHIVE_LOCKS: WeakValueDictionary[PydanticObjectId, asyncio.Lock] = WeakValueDictionary()
_ARCHIVE_STATES = ("CANCELLING", "CANCELLED", "COMPLETED")
_ARCHIVE_FAILURES = (ipy.errors.HTTPException, ipy.errors.TooManyChanges, ChannelLookupUnverified,
                     ClientError, TimeoutError, OSError, ValueError, TypeError)


@dataclass(frozen=True, slots=True)
class ArchiveProgress:
    threads: int = 0
    pending: int = 0


def pending_archive_filter() -> dict:
    # Missing/None covers editions closed before the archive receipt was introduced.
    return {"state": {"$in": list(_ARCHIVE_STATES)}, "thread_cleanup_at": {"$gt": int(time.time())},
            "thread_archive_pending": {"$ne": False}}


async def archive_final_threads(bot: ipy.Client, edition: EloFinal, *, report_existing: bool = False) -> ArchiveProgress:
    async with _ARCHIVE_LOCKS.setdefault(edition.id, asyncio.Lock()):
        current = await EloFinal.get(edition.id)
        if (current is None or current.state not in _ARCHIVE_STATES
                or current.thread_cleanup_at is None or current.thread_cleanup_at <= int(time.time())
                or (current.thread_archive_pending is False and not report_existing)):
            return ArchiveProgress()
        bindings: dict[str, set[int | None]] = {}
        for source in await Match.find({"final_id": str(current.id), "thread": {"$ne": None}}).to_list():
            bindings.setdefault(source.thread, set()).add(source.routing_channel_id or current.channel_id)
        threads = 0
        pending = 0
        for thread_id, parents in bindings.items():
            try:
                thread = await fetch_existing_channel(bot, int(thread_id))
                if thread is None:
                    continue
                if (not isinstance(thread, ipy.GuildPrivateThread) or str(thread.id) != thread_id
                        or parents != {thread.parent_id} or thread.owner_id != bot.user.id):
                    raise ChannelLookupUnverified(f"Thread {thread_id} does not match the saved Final binding.")
                threads += 1
                if not (thread.archived and thread.locked):
                    edited = await thread.edit(archived=True, locked=True)
                    if (not isinstance(edited, ipy.GuildPrivateThread) or edited.id != thread.id
                            or not (edited.archived and edited.locked)):
                        raise ChannelLookupUnverified(f"Discord did not confirm archiving thread {thread_id}.")
            except ipy.errors.NotFound:
                # Deleted between GET and PATCH: there is nothing left to archive.
                threads -= 1
            except _ARCHIVE_FAILURES:
                logging.getLogger(__name__).exception("Could not archive Final %s thread %s", current.id, thread_id)
                pending += 1
        await EloFinal.get_pymongo_collection().update_one(
            {"_id": current.id, "thread_cleanup_at": current.thread_cleanup_at, "state": {"$in": list(_ARCHIVE_STATES)},
             "thread_archive_pending": {"$ne": False}},
            {"$set": {"thread_archive_pending": pending != 0}},
        )
        return ArchiveProgress(threads, pending)
