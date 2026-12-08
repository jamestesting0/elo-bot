"""Visual review screens for the confirmations of irreversible staff commands and the refusals beside them."""
import asyncio
from unittest.mock import MagicMock, patch

import interactions as ipy

import elo_bot.extensions.data as data_module
from elo_bot.db import Match, Participant
from elo_bot.extensions.base import BaseCommands
from elo_bot.extensions.data import DataCommands
from elo_bot.features.base_store.controls import stored_base_control_refusal
from tests._contexts import answer_prompt
from tests._visual import screen

PLAYER_ID, OPPONENT_ID = "1100000000000000001", "1100000000000000002"


def _prompt(command, **options):
    """Open the command's real prompt and cancel it; the prompt is what the staff member reads first."""
    ctx = MagicMock(spec=ipy.SlashContext, id=7)
    answer_prompt(ctx, "cancel")
    with patch.object(data_module, "guard_full_reset"):
        asyncio.run(command.callback(ctx, **options))
    return ctx.send.await_args


def data_reset_all() -> dict:
    """`/data reset all` asks before deleting every match and player record."""
    return screen("Data reset all, confirmation", "/data reset all", call=_prompt(DataCommands(MagicMock()).data_reset_all))


def fingerprint_remove_all() -> dict:
    """Removing every base fingerprint asks first: `/base find` finds nothing until they are extracted again."""
    return screen("Fingerprint removal of every base, confirmation", "/base fingerprint remove",
                  call=_prompt(BaseCommands(MagicMock()).base_fingerprint_remove))


def stored_bases_opponent() -> dict:
    """The opponent presses Start Match or Undo on the other player's stored bases."""
    match = Match.model_construct(participants=[Participant(user_id=PLAYER_ID), Participant(user_id=OPPONENT_ID)])
    refusal = stored_base_control_refusal(match, 0, MagicMock(id=int(OPPONENT_ID)), 1, side_player_may_act=False)
    return screen("Stored bases, opponent refused", "Start Match on a Bases Stored message", content=refusal,
                  ephemeral=True)


SCREENS = {
    "confirm_data_reset_all": data_reset_all,
    "confirm_fingerprint_remove_all": fingerprint_remove_all,
    "reply_stored_bases_opponent": stored_bases_opponent,
}
