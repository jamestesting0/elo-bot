from datetime import datetime
from typing import Final

from beanie import Document
from pymongo import IndexModel

from elo_bot.db.result_models import ResultRecordSnapshot


MATCH_EDIT_DRAFT_INDEXES: Final = [IndexModel("expires_at", expireAfterSeconds=0, name="match_edit_draft_expiry")]


class MatchEditDraft(Document):
    """Unsaved `/data edit match` changes; the recorded match changes only when the editor saves."""

    owner_id: str
    original: ResultRecordSnapshot
    edited: ResultRecordSnapshot
    # Display names and current Elo as read when the editor opened, so redrawing the card needs no lookups.
    names: dict[str, str]
    elos: dict[str, int]
    revision: int = 0
    expires_at: datetime

    class Settings:
        name = "match_edit_drafts"
        use_state_management = True
