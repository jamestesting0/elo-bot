import asyncio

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


QUEUE_OPERATION_LOCK = asyncio.Lock()
