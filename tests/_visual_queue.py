"""Visual review screens for `/queue view` and its match-making button."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import elo_bot.extensions.queue as queue_module
from elo_bot.db import ServerState
from elo_bot.features.queue.policy import QUEUE_TIERS
from tests._visual import screen

NOW = 1_796_644_800  # 2026-12-07 12:00 UTC, the catalog's clock
USERS = {"400000000000000004": "Ember", "400000000000000005": "Atlas", "400000000000000006": "Quill"}
WAITING = {QUEUE_TIERS[3]: [("400000000000000004", 1124, 340), ("400000000000000005", 1097, 1260)],
           QUEUE_TIERS[2]: [("400000000000000006", 1208, 2300)]}


def _queues() -> list[SimpleNamespace]:
    return [SimpleNamespace(players=[SimpleNamespace(user_id=user, elo=elo) for user, elo, _ in WAITING.get(tier, [])],
                            entered_at={user: NOW - age for user, _, age in WAITING.get(tier, [])})
            for tier in QUEUE_TIERS]


def _run(callback, ctx, state: SimpleNamespace) -> None:
    async def set_disabled(disabled):
        changed = state.queue_disabled != disabled
        state.queue_disabled = disabled
        return changed

    guild = MagicMock(fetch_member=AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, display_name=USERS[user])))
    with patch.object(ServerState, "current", new=AsyncMock(return_value=state)), \
            patch.object(ServerState, "set_queue_disabled", new=set_disabled), \
            patch.object(queue_module, "Queue", MagicMock(find_one=AsyncMock(side_effect=_queues()))), \
            patch.object(queue_module, "member_guild", new=AsyncMock(return_value=guild)):
        asyncio.run(callback.callback.func(_COG, ctx))


_COG = queue_module.QueueCommands(MagicMock())


def view_enabled() -> dict:
    """The view says whether match-making runs and offers the one button that changes it."""
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    _run(_COG.queue_view, ctx, SimpleNamespace(queue_disabled=False))
    return screen("Queue view, match-making enabled", "/queue view", call=ctx.send.await_args, names=USERS)


def view_after_disable() -> dict:
    """Disable Match-making redraws the same view as its confirmation."""
    ctx = MagicMock(custom_id="queue_matchmaking|disable", defer=AsyncMock(), edit_origin=AsyncMock())
    _run(_COG.queue_matchmaking_toggle, ctx, SimpleNamespace(queue_disabled=False))
    return screen("Queue view, after Disable Match-making", "Disable Match-making on /queue view",
                  call=ctx.edit_origin.await_args, ephemeral=True, names=USERS)


SCREENS = {
    "queue_view_enabled": view_enabled,
    "queue_view_after_disable": view_after_disable,
}
