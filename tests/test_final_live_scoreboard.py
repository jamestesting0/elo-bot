import json
import unittest
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from interactions.api.http.http_client import HTTPClient
from PIL import Image, ImageChops

from elo_bot.config.presentation import RED_COLOR
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.db import EloFinal, Match, Participant
from elo_bot.db.season_models import FinalResultProgress
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun
from elo_bot.features.finals import announcement_board, result_publication, scoreboard
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.finals.rendering import Scoreboard, render_board

ROW_Y = (473, 535, 597, 659, 721, 783, 845)
# Star and destruction plates of the left player's district rows, measured on the template.
LEFT_ROW_PLATES = tuple((361, y - 22, 736, y + 22) for y in ROW_Y)


def attack(number: int, destruction: float | None, *, selected: bool | None = None, stars: int | None = None) -> dict:
    return {"attack_number": number, "invalid_replay": selected is False, "selected_for_score": selected,
            "stars": stars, "destruction": destruction}


def challenge(score: dict) -> dict:
    return {"posted_at": 1.0, "completed_at": None, "closed_at": None, "score": score}


def live_match(**overrides) -> Match:
    fields = dict(
        id=PydanticObjectId(), token="TOKEN", format="elo_final_seven", thread="555", msg="888", is_war=False,
        # A live start sets only the first side's time, as the match document records it.
        times=[100, None], final_started_times=[100, None], final_hosting_times=[100, None],
        scheduled_times=[None, None], hosts=[None, None], host_clans=["#CLAN", None],
        final_id=str(PydanticObjectId()), final_node_id="QF1", final_contestant_revision=1, final_attempt=1,
        routing_channel_id=999, final_superseded=False, final_result_id=None, final_result_operation=None,
        public_message_publication=None,
        participants=[Participant.model_construct(user_id="111", result=["3.100"] + [None] * 6),
                      Participant.model_construct(user_id="222", result=["2.85"] + [None] * 6)],
    )
    fields.update(overrides)
    return Match.model_construct(**fields)


def helper_run(match: Match, challenges: dict) -> HelperSequentialRun:
    snapshot = {"active_round": 2, "active_districts": {"player_1": "BL", "player_2": "BL"}, "challenges": challenges}
    return HelperSequentialRun.model_construct(
        id=PydanticObjectId(), match_id=match.id, side=LIVE_SIDE, final_contestant_revision=1, final_attempt=1,
        snapshot=snapshot, last_polled_at=1.0, created_at=1.0)


class TestLiveBoard(unittest.TestCase):
    def test_stored_scores_win_and_helper_fills_the_districts_still_being_played(self):
        match = live_match()
        run = helper_run(match, {
            "player_1": {
                # Helper's BC value differs from the stored score; the stored score is what counts.
                "BC": challenge({"status": "complete", "stars_gained": 1, "destruction_gained": 50.0, "attacks": []}),
                "BL": challenge({"status": "running", "attacks": [
                    attack(1, 35.0), attack(2, 35.0, selected=False), attack(3, 61.5, stars=1)]}),
            },
            "player_2": {
                "BL": challenge({"status": "complete", "stars_gained": 2, "destruction_gained": 73.0, "attacks": []}),
                "BW": challenge({"status": "pending", "attacks": []}),
            },
        })
        board = scoreboard.live_board(match, run)
        self.assertEqual(board.contestants, ("111", "222"))
        self.assertIsNone(board.winner)
        self.assertEqual(board.cells["111"][:3], [(3, 100), (1, 61.5), (None, None)])
        self.assertEqual(board.cells["222"][:3], [(2, 85), (2, 73.0), (None, None)])
        self.assertEqual(board.cells["111"][3:], [(None, None)] * 4)

    def test_partly_played_board_leaves_unplayed_districts_blank(self):
        final = EloFinal.model_construct(season_number=15, player_nicknames={"111": "Alice", "222": "Bob"})
        blank = [(None, None)] * len(FINAL_DISTRICTS)
        board = Scoreboard(("111", "222"), {"111": [(3, 100), (None, 35.0), *blank[2:]], "222": blank})
        with Image.open("assets/finals/elo_final_scoreboard.png") as template, \
                Image.open(BytesIO(render_board(final, board, {}))) as rendered:
            difference = ImageChops.difference(template.convert("RGB"), rendered).convert("L")
        self.assertIsNotNone(difference.crop(LEFT_ROW_PLATES[0]).getbbox())
        self.assertIsNotNone(difference.crop(LEFT_ROW_PLATES[1]).getbbox())
        for plate in LEFT_ROW_PLATES[2:]:
            with self.subTest(plate=plate):
                self.assertIsNone(difference.crop(plate).getbbox())


class TestLiveScoreboardRefresh(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.match = live_match()
        self.final = EloFinal.model_construct(id=PydanticObjectId(self.match.final_id), season_number=15,
                                              player_nicknames={})
        self.message = MagicMock(id=888, _channel_id=999, attachments=[], components=["spectate"],
                                 embeds=[ipy.Embed(title="**QF1 · Match Started**")])
        self.message.author.id = 42

        async def edit(**payload):
            # Discord may echo the image as attachment://scoreboard.png rather than the attachment's CDN URL.
            self.message.attachments = [MagicMock(id=7001, filename="scoreboard.png")]
            self.message.embeds = [deepcopy(payload["embeds"][0])]
            return self.message

        self.message.edit = AsyncMock(side_effect=edit)
        channel = MagicMock(fetch_message=AsyncMock(return_value=self.message))
        channel.guild.fetch_member = AsyncMock(return_value=None)
        self.bot = MagicMock(fetch_channel=AsyncMock(return_value=channel))
        self.bot.user.id = 42
        scoreboard.SHOWN_BOARDS.clear()
        self.render = self.enterContext(patch.object(scoreboard, "render_board", return_value=b"png"))
        self.enterContext(patch.object(scoreboard.Match, "get", new=AsyncMock(side_effect=lambda _: self.match)))
        self.enterContext(patch.object(scoreboard.EloFinal, "get", new=AsyncMock(return_value=self.final)))
        self.enterContext(patch.object(scoreboard, "latest_run", new=AsyncMock(return_value=None)))

    async def refresh(self, *, verify=False):
        await scoreboard.refresh_live_scoreboard(self.bot, self.match.id, verify=verify)

    async def test_live_board_is_attached_without_ending_the_announcement(self):
        await self.refresh()
        payload = self.message.edit.await_args.kwargs
        self.assertEqual(payload["file"].file_name, "scoreboard.png")
        self.assertEqual(payload["attachments"], [])
        self.assertEqual(payload["embeds"][0].title, "**QF1 · Match Started**")
        self.assertNotIn("components", payload)
        self.assertEqual(self.render.call_args.args[1].cells["111"][0], (3, 100))

    async def test_unchanged_scores_are_not_rendered_again_until_they_change(self):
        await self.refresh()
        await self.refresh()
        for _ in range(3):  # The 15-second sweep checks with verify.
            await self.refresh(verify=True)
        self.assertEqual(self.message.edit.await_count, 1)
        self.render.assert_called_once()
        self.match.participants[0].result[1] = "1.40"
        await self.refresh()
        self.assertEqual(self.message.edit.await_count, 2)
        self.assertEqual(self.render.call_args.args[1].cells["111"][1], (1, 40))

    async def test_verify_restores_a_board_another_edit_replaced(self):
        await self.refresh()
        # A later announcement edit rebuilt the embed without the image.
        self.message.embeds = [ipy.Embed(title="**QF1 · Match Started**")]
        await self.refresh()
        self.assertEqual(self.message.edit.await_count, 1)
        await self.refresh(verify=True)
        self.assertEqual(self.message.edit.await_count, 2)

    async def test_saved_result_aborted_match_and_war_style_match_keep_their_announcement(self):
        cases = {
            "result saved": {"final_result_id": "QF1:1"},
            "aborted": {"times": [None, None]},
            # Scheduling alone fills times; the announcement from an earlier aborted start must stay untouched.
            "scheduled, not started": {"times": [200, 200], "scheduled_times": [200, 200],
                                       "final_started_times": [None, None], "final_hosting_times": [None, None]},
            "war-style": {"is_war": True},
            "publication pending": {"public_message_publication": MagicMock(pending=True)},
        }
        for name, changes in cases.items():
            with self.subTest(name):
                self.match = live_match(**changes)
                await self.refresh(verify=True)
                self.message.edit.assert_not_awaited()

    async def test_restarted_match_after_an_abort_gets_its_board_back(self):
        await self.refresh()
        # Abort and restart: the restart rebuilds the announcement without the image, and only side 0 has a time.
        self.match = live_match(times=[300, None], final_started_times=[300, None], final_hosting_times=[300, None])
        self.message.embeds = [ipy.Embed(title="**QF1 · Match Started**")]
        await self.refresh(verify=True)
        self.assertEqual(self.message.edit.await_count, 2)
        self.assertEqual(self.message.edit.await_args.kwargs["embeds"][0].image.url, "attachment://scoreboard.png")

    async def test_deleted_announcement_is_skipped(self):
        self.bot.fetch_channel.return_value.fetch_message.return_value = None
        await self.refresh(verify=True)
        self.render.assert_not_called()


class TestAnnouncementEnd(unittest.IsolatedAsyncioTestCase):
    async def test_final_scoreboard_replaces_the_live_image_as_a_single_attachment(self) -> None:
        bot = ipy.Client()
        watch = ipy.Button(style=ipy.ButtonStyle.LINK, label="Watch", url="https://example.com/vod")
        spectate = ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="Spectate", custom_id="live_spectate|1")
        live_image = "https://cdn.discordapp.com/attachments/999/7001/scoreboard.png"
        message = bot.cache.place_message_data({
            "id": "888", "channel_id": "999",
            "embeds": [{"title": "**QF1 · Match Started**", "image": {"url": live_image}}],
            "attachments": [{"id": "7001", "filename": "scoreboard.png", "size": 20,
                             "url": live_image, "proxy_url": live_image}],
            "components": [ipy.ActionRow(spectate, watch).to_dict()],
        })
        request = AsyncMock(return_value={"id": "888", "channel_id": "999"})
        with patch.object(bot.http, "request", request):
            await announcement_board.attach_scoreboard(message, b"final scoreboard", ended=True)

        request.assert_awaited_once()
        form = HTTPClient._process_payload(request.await_args.kwargs["payload"], request.await_args.kwargs["files"])
        parts = {options["name"]: value for options, _, value in form._fields}
        payload = json.loads(parts.pop("payload_json"))
        self.assertEqual(parts, {"files[0]": b"final scoreboard"})
        self.assertEqual([(item["id"], item["filename"]) for item in payload["attachments"]], [(0, "scoreboard.png")])
        embed, = payload["embeds"]
        self.assertEqual(embed["title"], "**QF1 · Match Ended**")
        self.assertEqual(embed["color"], RED_COLOR)
        self.assertNotIn("image", embed)
        self.assertEqual([button["label"] for button in payload["components"][0]["components"]], ["Watch"])

    def message(self, title: str, *, board: bool) -> MagicMock:
        embed = ipy.Embed(title=title)
        if board:
            embed.set_image(url="https://cdn.discordapp.com/attachments/999/7001/scoreboard.png")
        message = MagicMock(id=888, _channel_id=999, embeds=[embed], components=["spectate"],
                            attachments=[MagicMock(id=7001, filename="scoreboard.png")] if board else [],
                            edit=AsyncMock())
        message.author.id = 42
        return message

    async def end(self, message: MagicMock) -> None:
        bot = MagicMock()
        bot.user.id = 42
        channel = MagicMock(fetch_message=AsyncMock(return_value=message))
        await announcement_board.end_announcement(bot, channel, 888, PydanticObjectId())

    async def test_a_live_board_left_on_an_ended_announcement_is_removed(self):
        # A forfeit or a failed final render leaves the last live board, which is not the result.
        message = self.message("**QF1 · Match Started**", board=True)
        await self.end(message)
        payload = message.edit.await_args.kwargs
        self.assertEqual(payload["embeds"][0].title, "**QF1 · Match Ended**")
        self.assertIsNone(payload["embeds"][0].image)
        self.assertEqual((payload["attachments"], payload["components"]), ([], []))

    async def test_a_published_final_board_is_kept(self):
        message = self.message("**QF1 · Match Ended**", board=True)
        message.embeds[0].color = RED_COLOR
        message.components = []
        await self.end(message)
        message.edit.assert_not_awaited()


class TestFinalizationLockOrder(unittest.IsolatedAsyncioTestCase):
    async def test_two_finalizations_publishing_each_others_results_both_finish(self):
        # Each finalization holds its own match lock and recovery publishes every result of the Final.
        matches = {str(PydanticObjectId()): SimpleNamespace(thread=thread) for thread in ("111", "222")}
        results = [SimpleNamespace(id=f"F:QF{index}:1", node_id=f"QF{index}", source_match_id=match_id,
                                   snapshot=SimpleNamespace(contestants=[]))
                   for index, match_id in enumerate(matches, 1)]
        published = FinalResultProgress(published=True, public_message_id="1", published_repair_pending=False,
                                        public_published_repair_pending=False)
        final = SimpleNamespace(id="F", repair_pending=False, player_nicknames={},
                                nodes={result.node_id: SimpleNamespace(result_id=result.id) for result in results},
                                result_progress={result.id.replace(".", "_"): published for result in results})

        async def finalize(thread: str) -> None:
            async with match_message_lock(thread):
                await anyio.sleep(0.01)
                for result in results:
                    await result_publication.publish_result(None, final, result)

        with (
            patch.object(result_publication, "reload_final", new=AsyncMock(return_value=final)),
            patch.object(result_publication.Match, "get", new=AsyncMock(side_effect=lambda value: matches[str(value)])),
        ):
            with anyio.fail_after(3):
                async with anyio.create_task_group() as group:
                    group.start_soon(finalize, "111")
                    group.start_soon(finalize, "222")
