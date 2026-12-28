import asyncio
from uuid import uuid4

from pymongo.write_concern import WriteConcern

from elo_bot.core.finals import FinalError
from elo_bot.db.system_models import SERVER_STATE_ID, ServerState

QUEUE_TIER_AGED = 0


QUEUE_TIER_MIXED = 1


QUEUE_TIER_PRIORITY = 2


QUEUE_TIER_NORMAL = 3


QUEUE_TIERS = [
    QUEUE_TIER_AGED,
    QUEUE_TIER_MIXED,
    QUEUE_TIER_PRIORITY,
    QUEUE_TIER_NORMAL,
]


QUEUE_MATCH_RANGES = {
    QUEUE_TIER_AGED: 250,
    QUEUE_TIER_MIXED: 200,
    QUEUE_TIER_PRIORITY: 150,
    QUEUE_TIER_NORMAL: 100,
}


QUEUE_TIER_NAMES = {
    QUEUE_TIER_AGED: "Aged",
    QUEUE_TIER_MIXED: "Mixed",
    QUEUE_TIER_PRIORITY: "Priority",
    QUEUE_TIER_NORMAL: "Normal",
}


def pair_limit(tier_a: int, tier_b: int) -> int:
    return max(QUEUE_MATCH_RANGES[tier_a], QUEUE_MATCH_RANGES[tier_b])


def allows_rematch(tier_a: int, tier_b: int) -> bool:
    return min(tier_a, tier_b) == QUEUE_TIER_MIXED


# (from tier, to tier, seconds a player waits in the from tier). Each player moves on their own timer.
QUEUE_PROMOTIONS = [
    (QUEUE_TIER_MIXED, QUEUE_TIER_AGED, 24 * 60 * 60),
    (QUEUE_TIER_PRIORITY, QUEUE_TIER_MIXED, 3 * 60 * 60),
    (QUEUE_TIER_NORMAL, QUEUE_TIER_PRIORITY, 3 * 60 * 60),
]


AUTOQUEUE_FOREVER_EXPIRY = 2 ** 63 - 1


class AdmissionLock(asyncio.Lock):
    """Fence beta Discord admission against BCC's transactional server_state writes.

    A time-based lease could expire during a Discord API call. Only the single
    beta bot clears an abandoned fence on startup, before accepting commands.
    """
    shared = False
    owner = ""

    @staticmethod
    def collection():
        return ServerState.get_pymongo_collection().with_options(write_concern=WriteConcern("majority"))

    async def enable(self):
        result = await self.collection().update_one(
            {"_id": SERVER_STATE_ID}, {"$set": {"bcc_protocol": 1}, "$unset": {"bcc_busy": ""}})
        if not result.matched_count:
            raise RuntimeError("Missing server state")
        self.shared = True

    async def slots(self, uid: str) -> dict:
        if not self.shared or not uid.isdecimal():
            return {}
        row = await self.collection().find_one({"_id": SERVER_STATE_ID}, {f"bcc_slots.{uid}": 1})
        if not row:
            raise RuntimeError("Missing server state")
        return row.get("bcc_slots", {}).get(uid, {})

    async def guard_identity(self, uid: str, session) -> None:
        """Conflict with simultaneous game entry in the caller's transaction."""
        if not self.shared:
            return
        path = f"bcc_slots.{uid}"
        result = await self.collection().update_one(
            {"_id": SERVER_STATE_ID, path + ".ranked": {"$exists": False},
             path + ".challenge": {"$exists": False}},
            {"$inc": {"bcc_revision": 1}}, session=session)
        if not result.matched_count:
            raise FinalError("Finish the Better Clan Capital match or search before changing this account.")

    async def __aenter__(self):
        await self.acquire()
        try:
            if self.shared:
                self.owner = uuid4().hex
                result = await self.collection().update_one(
                    {"_id": SERVER_STATE_ID, "bcc_busy": {"$exists": False}},
                    {"$set": {"bcc_busy": self.owner}})
                if not result.matched_count:
                    raise RuntimeError("Another queue writer holds admission")
        except BaseException:
            self.release()
            raise

    async def __aexit__(self, *args):
        try:
            if self.shared:
                await self.collection().update_one(
                    {"_id": SERVER_STATE_ID, "bcc_busy": self.owner}, {"$unset": {"bcc_busy": ""}})
        finally:
            self.release()


QUEUE_OPERATION_LOCK = AdmissionLock()
