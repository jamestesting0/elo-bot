import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from elo_bot.db import Match
from elo_bot.extensions.match import MatchCommands

NOW = 2_000_000_000


def match(participants, schedules, *, times=None, war=False, **fields):
    return Match.model_construct(
        token="-".join(participants), matched_time=NOW - 3600,
        participants=[SimpleNamespace(user_id=user) for user in participants],
        scheduled_times=schedules, times=list(schedules) if times is None else times, is_war=war,
        thread="123", **fields,
    )


class TestUpcomingList(unittest.IsolatedAsyncioTestCase):
    async def test_lists_current_live_once_and_only_the_individual_waiting_war_sides(self):
        rows = [
            match(("late-a", "late-b"), [NOW + 500, NOW + 400], war=True),
            match(("live-a", "live-b"), [NOW + 100, NOW + 100], scheduled_host_clans=["#VALID", None]),
            match(("part-a", "part-b"), [NOW + 200, NOW + 300], times=[NOW - 1, NOW + 300], war=True),
            match(("past-a", "past-b"), [NOW - 1, NOW - 1]),
            match(("aborted-a", "aborted-b"), [NOW + 40, NOW + 40], times=[None, None]),
            match(("cancelled-a", "cancelled-b"), [NOW + 50, NOW + 50], is_autowin=True),
            match(("final-a", "final-b"), [NOW + 80, NOW + 80], format="elo_final_seven"),
            match(("unscheduled-a", "unscheduled-b"), [None, None]),
        ]
        query = MagicMock(to_list=AsyncMock(return_value=rows))
        guild = SimpleNamespace(fetch_member=AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid, display_name=uid)))
        cog = MatchCommands(MagicMock(ext={}))
        ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        with (
            patch.object(Match, "find", return_value=query) as find,
            patch.object(Match, "find_all", return_value=query),
            patch("elo_bot.extensions.match.lifecycle.member_guild", new=AsyncMock(return_value=guild)),
            patch("elo_bot.extensions.match.lifecycle.datetime") as clock,
        ):
            clock.now.return_value.timestamp.return_value = NOW
            await cog.match_list.callback.func(cog, ctx, hidden=True)

        embed = ctx.send.await_args.kwargs["embed"]
        index = [embed.description.index(text) for text in ("live-a", "part-b", "late-b", "late-a")]
        self.assertEqual(index, sorted(index))
        for offset in (100, 300, 400, 500):
            self.assertEqual(embed.description.count(f"<t:{NOW + offset}:R>"), 1)
        self.assertIn(" vs. ", embed.description)
        self.assertIn("%23VALID", embed.description)
        for omitted in ("part-a", "past-a", "aborted-a", "cancelled-a", "final-a", "unscheduled-a"):
            self.assertNotIn(omitted, embed.description)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertEqual(find.call_args.args[0]["scheduled_times"], {"$gte": NOW})
