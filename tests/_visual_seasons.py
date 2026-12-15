"""Visual review screens for season information and statistics."""
import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from elo_bot.core.season_calendar import season_calendar
from elo_bot.features.embeds.elo_kings import PeakRating
from elo_bot.features.embeds.static import elo_information
from elo_bot.features.seasons.presentation import stats_controls, stats_embed
from elo_bot.features.seasons.stats import SeasonWindow, StatsAccumulator
from tests._season_stats_fixture import row, timestamp
from tests._visual import screen


def stats_current() -> dict:
    """`/season stats`, current season page, with challenges, two districts and an unrecorded match."""
    windows = [SeasonWindow("current", timestamp("2026-11-30"), timestamp("2026-12-07")),
               SeasonWindow("12", timestamp("2026-11-01"), timestamp("2026-11-30"))]
    current = windows[0]
    accumulator = StatsAccumulator()
    for index in range(12):
        districts = ("Capital Peak", "Wizard Valley") if index % 3 else ("Barbarian Camp",)
        accumulator.add(row(str(index), current.start + 3600 * (5 + 7 * index), districts if index != 11 else (),
                            is_challenge=index % 4 == 0), current)
    return screen("Season stats", "/season stats", embed=stats_embed(current, accumulator.finish(current)),
                  components=stats_controls(windows, 0))


def information() -> dict:
    calendar = season_calendar(datetime(2026, 11, 19, tzinfo=UTC), datetime(2026, 10, 4, tzinfo=UTC), None)
    players = MagicMock(user_id="user_id")
    players.find.return_value.project.return_value.sort.return_value.limit.return_value.to_list = AsyncMock(
        return_value=[PeakRating(user_id="235648483003072512", highest_elo=1702)],
    )
    with (patch("elo_bot.features.embeds.static.ongoing_season_calendar", return_value=calendar),
          patch("elo_bot.features.embeds.elo_kings.Player", new=players)):
        embed, controls, file = asyncio.run(elo_information(AsyncMock(fetch_user=AsyncMock(return_value=None))))
    capture = screen("Elo Information", "/embed", embed=embed, components=controls, file=file)
    # Keep Discord snowflakes exact when the renderer reads JSON in JavaScript.
    for action_row in capture["message"]["components"]:
        for button in action_row["components"]:
            if "id" in button["emoji"]:
                button["emoji"]["id"] = str(button["emoji"]["id"])
    return capture


SCREENS = {"season_stats_current": stats_current, "elo_information": information}
