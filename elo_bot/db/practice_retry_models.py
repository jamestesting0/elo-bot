import time
from typing import Literal

from beanie import Document, PydanticObjectId
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from elo_bot.db.auditlog_models import DiscordId

PRACTICE_RETRY_INDEXES = [
    # One practice retry per (match, player, district); rejected, failed, and cancelled attempts clear consumes_limit.
    IndexModel(
        [("match_id", ASCENDING), ("user_id", ASCENDING), ("district", ASCENDING)],
        unique=True,
        partialFilterExpression={"consumes_limit": True},
        name="practice_retry_district_once",
    ),
    # A player holds at most one open practice retry at a time.
    IndexModel(
        [("user_id", ASCENDING)],
        unique=True,
        partialFilterExpression={"open": True},
        name="practice_retry_active_user",
    ),
    IndexModel([("open", ASCENDING), ("expires_at", ASCENDING)], name="practice_retry_open_expiry"),
    IndexModel([("thread_id", ASCENDING), ("open", ASCENDING)], name="practice_retry_thread_open"),
]


class PracticeRetry(Document):
    """A Helper practice retry of one Helper-assigned district base after a player's match result is recorded."""

    match_id: PydanticObjectId
    match_token: str
    thread_id: DiscordId
    user_id: DiscordId
    player_name: str = ""
    wallet_id: str
    district: str
    clan_tag: str
    clan_name: str
    slot: Literal[1, 2]
    # Exact Clan.availability_str written while held; releasing compares against it so newer owners are left alone.
    hold: str
    message_id: DiscordId | None = None
    payment_kind: Literal["card", "tokens"]
    payment_price: int
    payment_key: str
    refunded: bool = False
    job_id: str | None = None
    job_status: Literal["queued", "running", "succeeded", "failed", "cancelled"] | None = None
    setup_started: bool = False
    state: Literal["CREATING", "QUEUED", "ACTIVE", "SUCCEEDED", "FAILED", "CANCELLED", "UNCERTAIN"] = "CREATING"
    open: bool = True
    consumes_limit: bool = True
    last_event: str | None = None
    created_at: float = Field(default_factory=time.time)
    expires_at: float | None = None
    finished_at: float | None = None

    class Settings:
        name = "practice_retries"
        use_state_management = True
        indexes = PRACTICE_RETRY_INDEXES
