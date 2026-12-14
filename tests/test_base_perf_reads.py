import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import interactions as ipy
from beanie.odm.fields import ExpressionField
from beanie.odm.utils.projection import get_projection

from elo_bot.config.ids import BOT_ID
from elo_bot.config.presentation import LINE_SEPERATOR_GIF
from elo_bot.extensions.base import BaseCommands, manage
from elo_bot.features.bases.layouts.queries import BaseLeaderboardRow, BaseListRow, sort_bases
from elo_bot.features.bases.layouts.ui import construct_base_leaderboard_string
from elo_bot.features.seasons.selection import SeasonWindowRow


class TestBaseReadPerformance(unittest.IsolatedAsyncioTestCase):
    async def test_sort_projects_only_used_fields_and_keeps_input_order_for_ties(self):
        rows = [
            BaseLeaderboardRow(builder_id=builder, records=[[0, stars, 100]] * 6)
            for builder, stars in [("9", 3), ("5", 1), ("2", 1)]
        ]
        query = MagicMock()
        query.find.return_value.project.return_value.to_list = AsyncMock(return_value=rows)

        result = await sort_bases(query)

        query.find.assert_called_once_with({"records.5": {"$exists": True}})
        projection_model = query.find.return_value.project.call_args.args[0]
        self.assertEqual(get_projection(projection_model), {"_id": 0, "builder_id": 1, "records": 1})
        self.assertEqual([row.builder_id for row in result], ["5", "2", "9"])

    async def test_sort_ranks_shown_average_stars_before_destruction(self):
        cases = {
            # 1.50⭐ 90% allows fewer stars than 1.53⭐ 55%, so it ranks first despite more destruction.
            "fewer stars": ([[0, 2, 90]] * 3 + [[0, 1, 90]] * 3, [[0, 2, 55]] * 53 + [[0, 1, 55]] * 47),
            # 2.004⭐ and 1.996⭐ both show as 2.00⭐, so the lower destruction ranks first.
            "equal shown stars": ([[0, 2, 60]] * 249 + [[0, 3, 60]], [[0, 2, 90]] * 249 + [[0, 1, 90]]),
        }
        for name, (better, worse) in cases.items():
            with self.subTest(name):
                query = MagicMock()
                query.find.return_value.project.return_value.to_list = AsyncMock(return_value=[
                    BaseLeaderboardRow(builder_id="worse", records=worse),
                    BaseLeaderboardRow(builder_id="better", records=better),
                ])

                result = await sort_bases(query)

                self.assertEqual([row.builder_id for row in result], ["better", "worse"])

    def test_list_sort_reads_only_computed_fields_not_records(self):
        self.assertEqual(get_projection(BaseListRow),
                         {"_id": 1, "entries": 1, "seed": 1, "stars": 1, "destruction": 1, "latest_attack": 1})

    def test_season_window_projection_omits_snapshots(self):
        self.assertEqual(get_projection(SeasonWindowRow), {"_id": 0, "season_number": 1, "start": 1, "end": 1})

    async def test_parallel_builder_lookups_raise_the_first_visible_rows_error(self):
        second_failed = asyncio.Event()
        first_error = LookupError("first visible builder")

        async def fetch_user(builder_id):
            if builder_id == "2":
                second_failed.set()
                raise LookupError("second visible builder")
            await second_failed.wait()
            raise first_error

        bot = SimpleNamespace(fetch_user=AsyncMock(side_effect=fetch_user))
        rows = [BaseLeaderboardRow(builder_id=builder, records=[]) for builder in ("9", "1", None, "2")]

        async with asyncio.timeout(5):
            with self.assertRaises(LookupError) as error:
                await construct_base_leaderboard_string(bot, rows, starting_index=1)

        self.assertIs(error.exception, first_error)
        self.assertEqual(bot.fetch_user.await_args_list, [call("1"), call("2")])

    async def test_expiration_warning_continues_after_a_discord_failure(self):
        failed, remaining = [
            SimpleNamespace(id=str(num), district="Barbarian Camp", expiration_date=100,
                            link="https://example.com/base", image_url="https://example.com/image")
            for num in (1, 2)
        ]
        forbidden = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        thread = SimpleNamespace(send=AsyncMock(side_effect=[forbidden, None, None]))
        bot = MagicMock(ext={}, user=SimpleNamespace(id=123), fetch_channel=AsyncMock(return_value=thread))
        cog = BaseCommands(bot)

        with (
            patch.object(manage, "BaseLayout") as layouts,
            patch.object(manage.helper_preserve, "automatically_renew_base", new_callable=AsyncMock) as renew,
            self.assertLogs(level="ERROR") as logs,
        ):
            layouts.expiration_date = ExpressionField("expiration_date")
            layouts.find.return_value.to_list = AsyncMock(return_value=[failed, remaining])
            await cog.base_expiration_warning.callback.func(cog)

        self.assertIs(logs.records[0].exc_info[1], forbidden)
        renew.assert_awaited_once_with(cog, remaining, "123")
        self.assertEqual(thread.send.await_count, 3)
        self.assertEqual(thread.send.await_args, call(LINE_SEPERATOR_GIF))

    async def test_startup_logs_the_failed_builder_warmup_without_blocking_scheduling(self):
        bot = MagicMock(user=SimpleNamespace(id=int(BOT_ID) + 1), ext={})
        cog = BaseCommands(bot)
        error = LookupError("missing builder")
        logged = asyncio.Event()

        with (
            patch.object(cog, "warm_builder_names", new=AsyncMock(side_effect=error)),
            patch.object(cog.base_expiration_warning, "start") as start_warning,
            patch.object(cog.refresh_similarity_buttons, "start") as start_refresh,
            patch("elo_bot.extensions.base.logging.error", side_effect=lambda *_args, **_kw: logged.set()) as log,
        ):
            await cog.on_start.callback(cog)
            async with asyncio.timeout(5):
                await logged.wait()

        self.assertTrue(cog._builder_names_task.done())
        self.assertIs(log.call_args.kwargs["exc_info"], error)
        bot.base_fingerprints.start.assert_called_once()
        start_warning.assert_called_once()
        start_refresh.assert_called_once()
