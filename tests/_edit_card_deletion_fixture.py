from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from elo_bot.db import RecordedMatch
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.extensions import data as data_commands


class EditCardDeletion:
    """Delete a recorded match the way `/data edit match` does: Confirm on the card's Delete prompt.

    Each deletion opens its own card, a snapshot of the record when it was opened; the outcome replaces the card
    (`ctx.edit_origin`).
    """

    def __init__(self, test, data: data_commands.DataCommands) -> None:
        self.data, self.drafts = data, {}
        test.enterContext(patch.object(data_commands, "load_match_edit", new=AsyncMock(
            side_effect=lambda draft_id, _user_id: self.drafts[draft_id])))

    async def __call__(self, ctx, record: RecordedMatch) -> None:
        draft_id = f"{len(self.drafts):024x}"
        self.drafts[draft_id] = SimpleNamespace(
            revision=0, original=ResultRecordSnapshot.model_validate(record.model_dump()))
        ctx.custom_id = f"match_edit_delete_confirm|{draft_id}|0"
        await self.data.match_edit_delete_confirm.callback.func(self.data, ctx)
