"""Visual review screens for `/help`, drawn from the bot's real commands and their role checks."""
import asyncio
import importlib
import inspect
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
    """The commands every extension declares, read from the classes. Loading the extensions would bind each
    class's command callbacks to the cogs made here, and tests that call a callback through its class would then
    run against these cogs instead of their own."""
    commands = []
    for name in EXTENSIONS:
        for _, cls in inspect.getmembers(importlib.import_module(name), inspect.isclass):
            if issubclass(cls, ipy.Extension) and cls is not ipy.Extension:
                commands += [command for _, command in inspect.getmembers(
                    # A group's base command has no callback and is not registered.
                    cls, lambda member: isinstance(member, (ipy.SlashCommand, ipy.ContextMenu))
                    and member.callback is not None)]
    return commands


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
