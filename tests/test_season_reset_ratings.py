import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, call, patch

import interactions as ipy
from types import SimpleNamespace
from beanie.odm.settings.document import DocumentSettings
from pymongo.errors import OperationFailure
from pymongo.read_concern import ReadConcern

from elo_bot.extensions import season as season_commands
from elo_bot.extensions.season import SeasonCommands
from tests._contexts import confirm_prompts, prompt_outcome
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.core.finals import FinalError
from elo_bot.db import Player, Season


class TestSeasonResetRatings(unittest.IsolatedAsyncioTestCase):
    async def test_reset_caps_ratings_and_preserves_lifetime_protection_and_archive(self) -> None:
        # Given: players at lifetime-protection, current-rating, and ceiling boundaries.
        cases = [
            (900, 1400, 950),
            (950, 950, 950),
            (950, 1200, 950),
            (975, 975, 965),
            (975, 1200, 965),
            (1000, 1000, 980),
            (1000, 1151, 980),
            (1000, 1200, 980),
            (1040, 1200, 1004),
            (1049, 1200, 1009),
            (1050, 1150, 1010),
            (1050, 1151, 1050),
            (1050, 1200, 1050),
            (1051, 1200, 1050),
            (1100, 1150, 1040),
            (1100, 1151, 1080),
            (1100, 1200, 1080),
            (1101, 1150, 1040),
            (1101, 1200, 1080),
            (1140, 1200, 1104),
            (1149, 1200, 1109),
            (1150, 1150, 1070),
            (1150, 1151, 1110),
            (1150, 1200, 1150),
            (1175, 1199, 1125),
            (1175, 1200, 1165),
            (1190, 1199, 1134),
            (1190, 1200, 1174),
            (1199, 1199, 1139),
            (1199, 1200, 1179),
            (1200, 1200, 1180),
            (1201, 1201, 1180),
            (1220, 1250, 1192),
            (1230, 1250, 1198),
            (1235, 1250, 1201),
            (1240, 1250, 1204),
            (1250, 1250, 1210),
            (1275, 1275, 1225),
            (1300, 1400, 1240),
            (1301, 1400, 1280),
            (1333, 1400, 1299),
            (1334, 1400, 1300),
            (1400, 1400, 1340),
            (1450, 1450, 1370),
            (1499, 1499, 1399),
            (1500, 1500, 1400),
            (1501, 1501, 1400),
            (1600, 1600, 1400),
            (1800, 1800, 1400),
            (2000, 2000, 1400),
            (2500, 2500, 1400),
        ]
        for model in (Player, Season):
            self.enterContext(patch.object(model, "_document_settings", DocumentSettings(
                name=model.__name__, use_state_management=True,
            )))
        players = [
            Player.model_construct(id=str(index), user_id=str(index), tag="#P", elo=elo, highest_elo=peak)
            for index, (elo, peak, _) in enumerate(cases)
        ]
        rows = {}
        for player in players:
            player._save_state()
            rows[player.id] = deepcopy(player.get_saved_state())
        archives = []
        events = []

        async def write(query, update, **kwargs):
            self.assertIs(kwargs["session"], session)
            row = rows[query["_id"]]
            row.update(deepcopy(update["$set"]))
            events.append("player")
            return deepcopy(row)

        session = object()

        async def insert_season(document, **kwargs):
            self.assertIs(kwargs["session"], session)
            archives.append(document)
            events.append("archive")
            return document

        async def send(*_args, **_kwargs):
            events.append("success")

        player_query = MagicMock(to_list=AsyncMock(return_value=players))
        season_query = MagicMock()
        season_query.sort.return_value.first_or_none = AsyncMock(return_value=None)
        collection = MagicMock(find_one_and_update=AsyncMock(side_effect=write))
        ctx = MagicMock(spec=ipy.SlashContext, id=123, defer=AsyncMock(), send=AsyncMock())
        used = confirm_prompts(self, season_commands)
        used.edit_origin.side_effect = send
        cog = SeasonCommands(MagicMock(ext={}, get_ext=MagicMock(return_value=None)))

        async def transaction(action):
            return await action(session)

        # When: the actual command persists the reset and archives the completed season.
        with (
            patch("elo_bot.extensions.season.transaction", new=transaction),
            patch.object(Player, "find_all", return_value=player_query) as find_players,
            patch.object(Player, "get_pymongo_collection", return_value=collection),
            patch.object(Season, "find_all", return_value=season_query) as find_seasons,
            patch.object(Season, "get", new=AsyncMock(return_value=None)) as get_archive,
            patch.object(Season, "insert", new=insert_season),
        ):
            await cog.season_reset.callback.func(cog, ctx, start_date="1", end_date="2")

        self.assertIs(get_archive.await_args.kwargs["session"], session)
        find_players.assert_called_once_with(session=session)
        # Once before the prompt for the season it confirms, then inside the transaction.
        self.assertEqual(find_seasons.call_args_list, [call(), call(session=session)])

        # Then: committed ratings obey the ceiling without rewriting peaks or historical ratings.
        for index, (elo, peak, expected) in enumerate(cases):
            with self.subTest(elo=elo, lifetime_peak=peak):
                self.assertEqual(rows[str(index)]["elo"], expected)
                self.assertEqual(rows[str(index)]["highest_elo"], peak)
        self.assertEqual(len(archives), 1)
        self.assertEqual(
            {player.player_id: player.elo for player in archives[0].players},
            {str(index): elo for index, (elo, _, _) in enumerate(cases)},
        )
        self.assertEqual(events[-2:], ["archive", "success"])
        used.edit_origin.assert_awaited_once()
        self.assertTrue(prompt_outcome(used).startswith(str(SUCCESS_EMOJI)))


class TestSeasonResetFeedback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.leaderboard = SimpleNamespace(refresh_cache=AsyncMock())
        self.embeds = SimpleNamespace(information=SimpleNamespace(refresh=AsyncMock(return_value=True)))
        extensions = {"LeaderboardCommands": self.leaderboard, "EmbedCommands": self.embeds}
        self.cog = SeasonCommands(MagicMock(ext={}, get_ext=MagicMock(side_effect=extensions.get)))
        self.ctx = MagicMock(spec=ipy.SlashContext, id=123, defer=AsyncMock(), send=AsyncMock())
        self.used = confirm_prompts(self, season_commands)
        self.enterContext(patch.object(SeasonCommands, "_latest_season_number", new=AsyncMock(return_value=0)))

    async def invoke(self):
        await self.cog.season_reset.callback.func(self.cog, self.ctx, start_date="1", end_date="2")

    async def test_standalone_mongo_is_refused_without_any_rating_write(self):
        with (
            patch("elo_bot.extensions.season.transaction",
                  new=AsyncMock(side_effect=FinalError("Transactions required"))),
            patch.object(Player, "find_all") as players,
        ):
            await self.invoke()

        players.assert_not_called()
        self.leaderboard.refresh_cache.assert_not_awaited()
        self.embeds.information.refresh.assert_not_awaited()
        self.assertTrue(prompt_outcome(self.used).startswith(str(ERROR_EMOJI)))
        self.assertIn("No ratings were reset", prompt_outcome(self.used))

    async def test_exhausted_commit_retries_require_majority_receipt(self):
        failure = OperationFailure("commit unknown", details={"errorLabels": ["UnknownTransactionCommitResult"]})
        for archive in (None, {"season_number": 1}):
            with self.subTest(archived=archive is not None):
                self.used.edit_origin.reset_mock()
                self.leaderboard.refresh_cache.reset_mock()
                find_one = AsyncMock(return_value=archive)
                collection = MagicMock()
                collection.with_options.return_value.find_one = find_one
                with (
                    patch("elo_bot.extensions.season.transaction", new=AsyncMock(side_effect=failure)),
                    patch.object(Season, "get_pymongo_collection", return_value=collection),
                ):
                    await self.invoke()
                collection.with_options.assert_called_once_with(read_concern=ReadConcern("majority"))
                find_one.assert_awaited_once()
                if archive is None:
                    self.leaderboard.refresh_cache.assert_not_awaited()
                    self.embeds.information.refresh.assert_not_awaited()
                    self.assertIn("Check the latest season archive", prompt_outcome(self.used))
                else:
                    self.leaderboard.refresh_cache.assert_awaited_once()
                    self.embeds.information.refresh.assert_awaited_once_with(force=True)
                    self.assertIn("season 1 is recorded", prompt_outcome(self.used))

    async def test_information_retry_does_not_report_a_failed_reset(self):
        self.embeds.information.refresh.return_value = False
        with patch("elo_bot.extensions.season.transaction", new=AsyncMock(return_value=(1, None))) as reset:
            await self.invoke()
        reset.assert_awaited_once()
        self.assertIn("season 1 is recorded", prompt_outcome(self.used))
        self.assertIn("Elo Information", prompt_outcome(self.used))
