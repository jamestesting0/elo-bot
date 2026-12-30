import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.core.match_results import format_partial_match_result, parse_partial_match_result
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.players.data_boundary import PLAYER_DATA_BOUNDARY
from elo_bot.db import Match
from elo_bot.extensions.match.result_store import side_result_revision
from tests._patch_sites import patch_sites


VALID_RESULT = "0.0\n3.100\n2.20"
MALFORMED_RESULTS = (
    "4.100\n3.100\n2.20",
    "3.101\n3.100\n2.20",
    "-1.50\n3.100\n2.20",
    "3.-1\n3.100\n2.20",
    "3.100\n3.100\n2.20\n0.0",
    "3.100\n3.100\n2.20 trailing",
)
INVALID_RESULTS = ("3.100\n2.20", *MALFORMED_RESULTS)


class TestMatchResultGuards(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = MagicMock()
        self.bot.owner.id = 123456789
        self.bot.fetch_user = AsyncMock(return_value=MagicMock(mention="<@111>"))
        self.cog = MatchCommands(self.bot)

    def test_partial_match_result_parse_and_format_round_trip(self):
        cases = (
            ([None, None, None], None, ["", "", ""]),
            (["3.100", None, None], "3.100", ["3.100", "", ""]),
            (["3.100", "2.90", ""], "3.100\n2.90", ["3.100", "2.90", ""]),
            (["3.100", "", "2.80"], "3.100\n\n2.80", ["3.100", "", "2.80"]),
            (["", "2.80", ""], "\n2.80", ["", "2.80", ""]),
            (["3.100", "2.90", "2.80"], "3.100\n2.90\n2.80", ["3.100", "2.90", "2.80"]),
        )
        for stored, formatted, parsed in cases:
            with self.subTest(stored=stored):
                self.assertEqual(format_partial_match_result(stored), formatted)
                self.assertEqual(parse_partial_match_result(formatted), parsed)
        for bad in MALFORMED_RESULTS:
            with self.subTest(bad=bad):
                self.assertIsNone(parse_partial_match_result(bad))

    @patch.object(MatchCommands, "_store_partial_match_results", new_callable=AsyncMock)
    @patch.object(MatchCommands, "_process_match_results", new_callable=AsyncMock)
    async def test_result_submit_modal_rejects_malformed_result_for_either_player(
            self, process_results, store_partial):
        for field in ("player1", "player2"):
            for invalid_result in MALFORMED_RESULTS:
                with self.subTest(field=field, invalid_result=invalid_result):
                    # Given: one player has a malformed or out-of-range result.
                    ctx = MagicMock(spec=ipy.ModalContext)
                    ctx.custom_id = "result_modal|TOKEN|0123456789abcdef"
                    ctx.defer = AsyncMock()
                    ctx.send = AsyncMock()
                    process_results.reset_mock()
                    store_partial.reset_mock()
                    response = {"player1": VALID_RESULT, "player2": VALID_RESULT}
                    response[field] = invalid_result

                    # When: the helper submits both players' results.
                    await self.cog.result_submit_modal.callback(ctx, **response)

                    # Then: neither finalization nor partial storage runs.
                    process_results.assert_not_awaited()
                    store_partial.assert_not_awaited()
                    self.assertIn("invalid", ctx.send.await_args.args[0].lower())

    @patch.object(MatchCommands, "_store_partial_match_results", new_callable=AsyncMock)
    @patch.object(MatchCommands, "_process_match_results", new_callable=AsyncMock)
    async def test_result_submit_modal_routes_partial_results_to_partial_store(
            self, process_results, store_partial):
        for label, response, expected in (
                ("only player1 complete", {"player1": VALID_RESULT, "player2": ""},
                 (["0.0", "3.100", "2.20"], ["", "", ""])),
                ("two districts on player1", {"player1": "3.100\n2.20", "player2": VALID_RESULT},
                 (["3.100", "2.20", ""], ["0.0", "3.100", "2.20"])),
                ("internal blank line", {"player1": "3.100\n\n2.80", "player2": None},
                 (["3.100", "", "2.80"], ["", "", ""])),
        ):
            with self.subTest(label):
                ctx = MagicMock(spec=ipy.ModalContext)
                ctx.custom_id = "result_modal|TOKEN|0123456789abcdef"
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock()
                process_results.reset_mock()
                store_partial.reset_mock()

                await self.cog.result_submit_modal.callback(ctx, **response)

                process_results.assert_not_awaited()
                store_partial.assert_awaited_once_with(ctx, "TOKEN", expected, "0123456789abcdef")

    @patch.object(MatchCommands, "_process_match_results", new_callable=AsyncMock)
    async def test_result_submit_modal_accepts_boundary_values(self, process_results):
        # Given: both players have exactly three bounded results.
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        response = {"player1": VALID_RESULT, "player2": VALID_RESULT}
        data_generation = PLAYER_DATA_BOUNDARY.generation

        # When: the helper submits the results.
        await self.cog.result_submit_modal.callback(ctx, **response)

        # Then: the validated payload reaches result processing once.
        process_results.assert_awaited_once_with(ctx, response, data_generation=data_generation)

    @patch('elo_bot.extensions.match.results.record_match', new_callable=AsyncMock)
    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    async def test_match_submit_rejects_invalid_result_for_either_player(
            self, mock_player, mock_record_match):
        for field in ("player1_result", "player2_result"):
            for invalid_result in INVALID_RESULTS:
                with self.subTest(field=field, invalid_result=invalid_result):
                    # Given: two registered players and one invalid slash-command result.
                    ctx = MagicMock(spec=ipy.SlashContext)
                    ctx.guild = MagicMock()
                    ctx.defer = AsyncMock()
                    ctx.send = AsyncMock()
                    player1 = MagicMock(spec=ipy.User, id=111, mention="<@111>")
                    player2 = MagicMock(spec=ipy.User, id=222, mention="<@222>")
                    mock_player.find_one = AsyncMock(side_effect=[
                        MagicMock(elo=1300, capital_peak_enabled=False),
                        MagicMock(elo=1300, capital_peak_enabled=False),
                    ])
                    mock_record_match.reset_mock()
                    results = {
                        "player1_result": VALID_RESULT.replace("\n", "/"),
                        "player2_result": VALID_RESULT.replace("\n", "/"),
                    }
                    results[field] = invalid_result.replace("\n", "/")

                    # When: staff manually submit the match.
                    await self.cog.match_submit.callback(
                        ctx,
                        player1=player1,
                        player2=player2,
                        district1="Barbarian Camp",
                        district2="Balloon Lagoon",
                        district3="Dragon Cliffs",
                        **results,
                    )

                    # Then: the invalid result never reaches recording.
                    mock_record_match.assert_not_awaited()
                    self.assertIn("invalid", ctx.send.await_args.args[0].lower())

    @patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_resubmit_modal_rejects_invalid_result_before_history_lookup(
            self, mock_match, mock_player):
        for field in ("player1", "player2"):
            for invalid_result in INVALID_RESULTS:
                with self.subTest(field=field, invalid_result=invalid_result):
                    # Given: a finished match and one invalid corrected result.
                    ctx = MagicMock(spec=ipy.ModalContext)
                    ctx.custom_id = "resubmit_modal|token"
                    ctx.defer = AsyncMock()
                    ctx.send = AsyncMock()
                    match = MagicMock(spec=Match)
                    match.result_operation = None
                    match.autowin_winner_id = None
                    match.autowin_completed = False
                    match.participants = [MagicMock(user_id="111"), MagicMock(user_id="222")]
                    match.final_districts = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
                    mock_match.find_one = AsyncMock(return_value=match)
                    mock_player.find_one = AsyncMock(return_value=None)
                    response = {"player1": VALID_RESULT, "player2": VALID_RESULT}
                    response[field] = invalid_result

                    # When: staff submit the correction.
                    await self.cog.resubmit_modal.callback(ctx, **response)

                    # Then: no player history is loaded or mutated.
                    mock_player.find_one.assert_not_awaited()
                    self.assertIn("invalid", ctx.send.await_args.args[0].lower())

    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    async def test_result_store_modal_rejects_out_of_range_entry(self, mock_match):
        for invalid_entry, error in (("4.50", "incorrect"), ("3.101", "incorrect"), ("-1.50", "incorrect"),
                                     ("3.-1", "incorrect"), ("3.100\n2.90\n1.80\n2.70", "at most")):
            with self.subTest(invalid_entry=invalid_entry):
                # Given: an incremental result modal with one out-of-range entry.
                ctx = MagicMock(spec=ipy.ModalContext)
                ctx.custom_id = f"store_modal|token|0|{side_result_revision([None, None, None])}"
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock()
                match = MagicMock(spec=Match)
                match.result_operation = None
                match.autowin_winner_id = None
                match.autowin_completed = False
                match.id = "MATCH"
                match.is_war = True
                match.old_msgs = [123, None]
                match.times = [100, None]
                match.hosts = [None, None]
                match.host_clans = [None, None]
                ctx.message = MagicMock(id=123)
                match.participants = [
                    MagicMock(user_id="111", result=[None, None, None]),
                    MagicMock(user_id="222", result=[None, None, None]),
                ]
                write = match.get_pymongo_collection.return_value.update_one = AsyncMock()
                mock_match.find_one = AsyncMock(return_value=match)

                # When: the helper stages the entry.
                await self.cog.result_store_modal.callback.func(
                    self.cog,
                    ctx,
                    results=invalid_entry,
                )

                # Then: no participant result is persisted.
                write.assert_not_awaited()
                self.assertIn(error, ctx.send.await_args.args[0].lower())


if __name__ == "__main__":
    unittest.main()


class DistrictScoring(unittest.TestCase):
    def test_equal_performances_are_independent_of_district_order(self):
        from elo_bot.core.elo import calculate_elo
        for damage in ([50, 99, 88], [99, 50, 88]):
            self.assertEqual(calculate_elo(1100, 1100, [2]*3, damage, [2]*3, [80]*3, False), 1079)
