"""Visual review screens for season statistics."""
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


SCREENS = {"season_stats_current": stats_current}
