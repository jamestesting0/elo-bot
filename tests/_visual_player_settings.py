"""Visual review screens for `/player settings`."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

import elo_bot.extensions.player as player_module
from elo_bot.db import Player
from tests._visual import screen

NOW = 1_796_644_800  # 2026-12-07 12:00 UTC, the catalog's clock
NOVA = "400000000000000001"
USERS = {NOVA: "Nova", "400000000000000002": "Rook", "400000000000000003": "Kite"}


def _player(**fields) -> Player:
    return Player.model_construct(**{"id": NOVA, "user_id": NOVA, "tag": "#NOVA", "elo": 1180, "highest_elo": 1210,
                                     **fields})


def _member(user: str) -> MagicMock:
    member = MagicMock(id=int(user))
    member.display_name = USERS.get(user, f"Player {user[-3:]}")
    return member


def _author() -> MagicMock:
    author = MagicMock(id=int(NOVA), display_name="Nova")
    author.display_avatar.url = "assets/images/elo-bot.png"
    return author


def _run(callback, ctx, player: Player) -> None:
    async def update(document, *operations, **_kwargs):
        for operation in operations:
            for path, value in dict(operation).get("$set", {}).items():
                field, _, index = path.partition(".")
                if index:
                    getattr(document, field)[int(index)] = value
                else:
                    setattr(document, field, value)
        return document

    members = AsyncMock(side_effect=lambda _guild, users: {user: _member(user) for user in users})
    cog = player_module.PlayerCommands(MagicMock())
    with patch.object(player_module, "Player", MagicMock(find_one=AsyncMock(return_value=player))), \
            patch.object(Player, "update", new=update), \
            patch.object(player_module, "member_guild", new=AsyncMock()), \
            patch.object(player_module, "fetch_members", new=members):
        asyncio.run(callback.callback.func(cog, ctx))


def _command(callback, player: Player):
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock(), author=_author())
    _run(callback, ctx, player)
    return ctx.send.await_args


def settings_new() -> dict:
    """A new player sees every default and can set all three districts."""
    call = _command(player_module.PlayerCommands.player_settings, _player())
    return screen("Player settings, defaults", "/player settings", call=call, names=USERS)


def settings_configured() -> dict:
    """Timed autoqueue, challenges and Capital Peak off, two blocked players and both preset fallbacks."""
    call = _command(player_module.PlayerCommands.player_settings, _player(
        auto_queue=str(NOW + 5 * 86400), challenge=False, capital_peak_enabled=False,
        blocked_users=["400000000000000002", "400000000000000003"],
        district_presets=["Wizard Valley", "Golem Quarry", "Capital Peak"],
        secondary_district_presets=["Skeleton Park", None, "Goblin Mines"]))
    return screen("Player settings, configured", "/player settings", call=call, names=USERS)


def settings_after_click() -> dict:
    """Picking Forever redraws the panel in place; there is no separate receipt."""
    ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"settings|autoqueue|{NOVA}|0", values=["Forever"],
                    message=None, defer=AsyncMock(), edit_origin=AsyncMock(), author=_author())
    _run(player_module.PlayerCommands.settings_autoqueue, ctx, _player(
        blocked_users=["400000000000000002"], district_presets=["Skeleton Park", "Balloon Lagoon", "Dragon Cliffs"]))
    return screen("Player settings, after choosing Forever", "Change autoqueue on /player settings",
                  call=ctx.edit_origin.await_args, ephemeral=True, names=USERS)


def settings_blocked_pages() -> dict:
    """23 blocked players: the list pages ten at a time, with its pager right under it."""
    blocked = [f"4000000000000001{index:02d}" for index in range(23)]
    ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"settings|blockedpage|{NOVA}|1", values=[],
                    message=None, defer=AsyncMock(), edit_origin=AsyncMock(), author=_author())
    _run(player_module.PlayerCommands.settings_blocked_page, ctx, _player(blocked_users=blocked))
    return screen("Player settings, blocked challengers page 2", "▶️ under Blocked Challengers on /player settings",
                  call=ctx.edit_origin.await_args, ephemeral=True, names=USERS)


def settings_partial_presets() -> dict:
    """Two of three presets set; the third offers No Preset."""
    call = _command(player_module.PlayerCommands.player_settings,
                    _player(district_presets=["Skeleton Park", "Golem Quarry", None]))
    return screen("Player settings, two presets", "/player settings", call=call, names=USERS)


def settings_unset_fallback() -> dict:
    """Wizard Valley has a fallback, and Capital Peak still offers a choice."""
    call = _command(player_module.PlayerCommands.player_settings, _player(
        district_presets=["Wizard Valley", "Balloon Lagoon", "Capital Peak"],
        secondary_district_presets=["Barbarian Camp", None, None]))
    return screen("Player settings, unset fallback", "/player settings", call=call, names=USERS)


SCREENS = {
    "player_settings_new": settings_new,
    "player_settings_configured": settings_configured,
    "player_settings_after_click": settings_after_click,
    "player_settings_blocked_pages": settings_blocked_pages,
    "player_settings_partial_presets": settings_partial_presets,
    "player_settings_unset_fallback": settings_unset_fallback,
}
