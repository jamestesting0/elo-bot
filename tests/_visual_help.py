"""Visual review screens for `/help`, drawn from the bot's real commands and their role checks."""
import asyncio
from functools import cache
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.app.extensions import EXTENSIONS
from elo_bot.config.ids import LVL1_ROLES, MAIN_GUILD
from elo_bot.extensions.help import HelpCommands
from tests._visual import screen


@cache
def _commands() -> list[ipy.InteractionCommand]:
    bot = ipy.Client()
    for name in EXTENSIONS:
        bot.load_extension(name)
    return bot.application_commands


def _manual(category: str | None, roles=()) -> dict:
    cog = HelpCommands(MagicMock(application_commands=_commands()))
    ctx = MagicMock(spec=ipy.ComponentContext if category else ipy.SlashContext, send=AsyncMock(),
                    edit_origin=AsyncMock(), values=[category])
    ctx.author.id = 41
    ctx.author.has_role = MagicMock(side_effect=lambda role: role in roles)
    ctx.guild_id = MAIN_GUILD
    ctx.message = SimpleNamespace(interaction=SimpleNamespace(user=SimpleNamespace(id=41)))
    # The player has not joined the automatic match thread, so /self stays hidden from them.
    with patch("elo_bot.extensions.self_service.is_automatic_thread_member", new=AsyncMock(return_value=False)):
        if category is None:
            asyncio.run(cog.help.callback.func(cog, ctx))
            return ctx.send.await_args.kwargs
        asyncio.run(cog.help_category_select.callback.func(cog, ctx))
    return {**ctx.edit_origin.await_args.kwargs, "ephemeral": True}


def player() -> dict:
    """A player's manual: staff commands and staff-only categories are left out."""
    return screen("Help for a player", "/help", **_manual(None))


def manager() -> dict:
    """A level-1 manager also sees the Data category."""
    return screen("Help for a manager, Data", "/help → Data", **_manual("Data", LVL1_ROLES[:1]))


SCREENS = {
    "help_player": player,
    "help_manager_data": manager,
}
