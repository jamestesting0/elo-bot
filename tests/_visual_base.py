"""Visual review screens for base lists, leaderboards and `/base edit`."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch


import elo_bot.extensions.base.leaderboard as leaderboard_module
import elo_bot.extensions.base.manage as manage_module
import elo_bot.extensions.season as season_module
from elo_bot.config.presentation import ASSETS_URL
from elo_bot.db import BaseLayout, DistrictSeasonData
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.layouts import list_view
from elo_bot.features.bases.layouts.queries import BaseLeaderboardRow
from tests._visual import screen

NOW = 1_796_644_800  # 2026-12-07 12:00 UTC, the catalog's clock
USERS = {"400000000000000004": "Ember", "400000000000000005": "Atlas", "400000000000000006": "Quill",
         "400000000000000003": "Rook"}
# (builder, attacks, average stars, average destruction)
ROWS = [("400000000000000004", 41, 1.37, 71.20), ("400000000000000006", 33, 1.52, 74.85),
        ("400000000000000005", 58, 1.61, 77.02), ("400000000000000003", 12, 1.75, 80.41)]
LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A7%3AAAAAA"


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.fetch_user = AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, display_name=USERS[user]))
    return bot


def base_leaderboard() -> dict:
    """`/base leaderboard` keeps its selects and pager; only the title is shorter."""
    rows = [BaseLeaderboardRow(builder_id=user, records=[["attacker", stars, destruction]] * attacks)
            for user, attacks, stars, destruction in ROWS]
    cog = BaseCommands(_bot())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    with patch.object(leaderboard_module, "BaseLayout"), \
            patch.object(leaderboard_module, "sort_bases", new=AsyncMock(return_value=rows)):
        asyncio.run(cog.base_leaderboard.callback.func(cog, ctx, "Golem Quarry"))
    return screen("Base leaderboard, shorter title", "/base leaderboard district:Golem Quarry",
                  call=ctx.send.await_args, names=USERS)


def season_base_leaderboard() -> dict:
    """`/season base leaderboard` keeps its layout; only the title is shorter."""
    data = [DistrictSeasonData(builder_id=user, attacks=attacks, average_stars=stars,
                               average_destruction=destruction) for user, attacks, stars, destruction in ROWS]
    season = SimpleNamespace(season_number=14, start=NOW - 64 * 86400, end=NOW - 6 * 86400,
                             districts={"Golem Quarry": data})
    cog = season_module.SeasonCommands(_bot())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    with patch.object(season_module, "Season", MagicMock(find_one=AsyncMock(return_value=season))):
        asyncio.run(cog.season_base_leaderboard.callback.func(cog, ctx, 14, "Golem Quarry"))
    return screen("Season base leaderboard, shorter title",
                  "/season base leaderboard season:14 district:Golem Quarry", call=ctx.send.await_args, names=USERS)


def base_edit() -> dict:
    """`/base edit` lists each changed field as old → new."""
    stored = MagicMock(district="Golem Quarry", link=LINK, quality="Good", builder_id="400000000000000004",
                       expiration_date=NOW + 9 * 86400)
    stored.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    cog = BaseCommands(MagicMock())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    builder = SimpleNamespace(id=400000000000000006, bot=False)
    with patch.object(manage_module, "BaseLayout", MagicMock(find_one=AsyncMock(return_value=stored))):
        asyncio.run(cog.base_edit.callback.func(cog, ctx, LINK, quality="Excellent", builder=builder,
                                                expired=True))
    return screen("Base edit, three fields changed", "/base edit", call=ctx.send.await_args, names=USERS)


def base_defense_log() -> dict:
    builder, attacker = "400000000000000004", "400000000000000003"
    base = BaseLayout.model_construct(
        id="000000000000000000000001", district="Barbarian Camp", link=LINK, quality="Good",
        image_url=f"{ASSETS_URL}/unavailable.png", expiration_date=NOW + 12 * 86400, builder_id=builder,
        records=[[attacker, 2, 97, NOW - days * 86400] for days in range(90, 99)],
    )
    names = {builder: "**Ember**", attacker: "**Rook**"}
    with patch.object(list_view, "_base_names", new=AsyncMock(return_value=names)):
        card = asyncio.run(list_view.base_defense_card(MagicMock(), base, 0))
    return screen("Barbarian Camp Base, defense log", "/base list embed_type:Defense Log",
                  components=[card], ephemeral=True, names=USERS)


def fingerprint_extract_refusal() -> dict:
    """`batch_size` belongs to the every-base run, so it is refused with one base."""
    cog = BaseCommands(MagicMock())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    asyncio.run(cog.base_fingerprint_extract.callback.func(cog, ctx, LINK, 4))
    return screen("Fingerprint extract, batch size with one base", "/base fingerprint extract",
                  call=ctx.send.await_args)


SCREENS = {
    "base_leaderboard": base_leaderboard,
    "season_base_leaderboard": season_base_leaderboard,
    "base_edit": base_edit,
    "base_defense_log": base_defense_log,
    "fingerprint_extract_refusal": fingerprint_extract_refusal,
}
