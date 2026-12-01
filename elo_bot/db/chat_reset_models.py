import time
from typing import Literal

from beanie import Document
from pydantic import Field
from pymongo import ASCENDING, DESCENDING, IndexModel

from elo_bot.db.auditlog_models import DiscordId

CLAN_CHAT_RESET_INDEXES = [
    IndexModel([("open", ASCENDING), ("created_at", DESCENDING)], name="clan_chat_reset_open"),
    IndexModel([("clan_tag", ASCENDING), ("created_at", DESCENDING)], name="clan_chat_reset_clan"),
]


class ClanChatReset(Document):
    """A Helper chat reset. While open it holds its clan; a restarted bot cancels it and frees the clan."""
    clan_tag: str
    clan_name: str
    # The exact availability text written while the reset runs; releasing compares against it.
    hold: str
    requested_by: DiscordId
    channel_id: DiscordId
    job_id: str | None = None
    message_id: DiscordId | None = None
    created_at: float = Field(default_factory=time.time)
    open: bool = True
    # Helper's latest status and progress event, saved as they change.
    job_status: Literal["queued", "running", "succeeded", "failed", "cancelled"] | None = None
    last_event: str | None = None
    finished_at: float | None = None
    # The final progress-message text, kept for `/match helper status`.
    outcome: str | None = None

    class Settings:
        name = "clan_chat_resets"
        use_state_management = True
        indexes = CLAN_CHAT_RESET_INDEXES
