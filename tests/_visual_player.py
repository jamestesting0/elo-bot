"""Player profiles when the Clash API cannot be reached."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import coc
import interactions as ipy

from elo_bot.extensions.player import PlayerCommands
from tests._visual import screen


async def _profile(name, state):
    bot = MagicMock()
    bot.ext = {}
    bot.coc_client.get_player = AsyncMock(side_effect=coc.Maintenance(503))
    cog = PlayerCommands(bot)
    ctx = MagicMock(spec=ipy.SlashContext)
    ctx.author.id = 123
    ctx.author.display_name = "Example Player"
    ctx.author.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/1.png"
    ctx.defer = AsyncMock()
    ctx.send = AsyncMock()
    player = MagicMock(
        elo=1000, highest_elo=1100, tag="#P1", last_known_name=name, wins=0, avg_stars=0,
        avg_destruction=0, opponent_avg_stars=0, opponent_avg_destruction=0, matches=[],
    )
    with patch("elo_bot.extensions.player.Player") as players, \
            patch("elo_bot.extensions.player.Season") as seasons, \
            patch("elo_bot.extensions.player.ensure_wallet", new=AsyncMock()), \
            patch("elo_bot.extensions.player.wallet_summary", new=AsyncMock(return_value=(5000, 0))):
        players.find_one = AsyncMock(return_value=player)
        players.find.return_value.count = AsyncMock(return_value=0)
        players.elo.__gt__ = MagicMock(return_value=True)
        seasons.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[])
        await cog.player_profile.callback.func(cog, ctx, user=None, hidden=False)
    return screen(state, "/player profile during API maintenance", call=ctx.send.await_args,
                  invoked={"user": "Example Player", "command": "/player profile"})


def cached_profile():
    return asyncio.run(_profile("Example", "Name known from an earlier refresh"))


def unknown_profile():
    return asyncio.run(_profile(None, "Name never fetched"))


SCREENS = {"player_profile_cached_name": cached_profile, "player_profile_unknown_name": unknown_profile}
