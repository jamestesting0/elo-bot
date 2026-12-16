from dataclasses import dataclass
from enum import StrEnum


class TokenItem(StrEnum):
    PRIORITY_PRO = "queue_priority_pro"
    PRIORITY_ULTRA = "queue_priority_ultra"
    DISTRICT = "district_choice"
    CHALLENGE = "challenge_override"
    PROTECTION = "rank_protection"
    EXP = "exp_potion"
    RETRY = "retry_card"


@dataclass(frozen=True, slots=True)
class ItemListing:
    name: str
    price: int
    description: str
    activatable: bool = True


ITEMS = {
    TokenItem.PRIORITY_PRO: ItemListing("Queue Priority Pro", 1000, "Start one queue tier higher."),
    TokenItem.RETRY: ItemListing(
        "Retry Card", 1000,
        "Practice one Helper base after your result is recorded with `/match retry`.",
        activatable=False,
    ),
    TokenItem.PRIORITY_ULTRA: ItemListing("Queue Priority Ultra", 2000, "Start two queue tiers higher."),
    TokenItem.DISTRICT: ItemListing("District Choice", 2000, "Reserve one eligible district for a queued match."),
    TokenItem.CHALLENGE: ItemListing("Challenge Override", 2500, "Use to get a private challenge code immediately."),
    TokenItem.PROTECTION: ItemListing("Rank Protection", 4000, "Protect your league boundary on one loss per season."),
    TokenItem.EXP: ItemListing("EXP Potion", 10000, "Grants 3,000 server EXP when used."),
}

MAX_TOKENS = 2**63 - 1
