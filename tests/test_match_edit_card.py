import asyncio
import json
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.emojis import ERROR_EMOJI, LOSS_EMOJI, SUCCESS_EMOJI, WIN_EMOJI
from elo_bot.core.parsing import past_timestamp
from elo_bot.db import MatchDistrictStats, MatchPlayerStats
from elo_bot.db.match_edit_models import MatchEditDraft
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.extensions import data as data_commands
from elo_bot.features.results.edit_ui import match_edit_components, match_edit_embed
from elo_bot.features.results.edits import MatchEditError, with_elo_change, with_score, with_type

DISTRICTS = ("Wizard Valley", "Balloon Lagoon", "Dragon Cliffs")


def player(opponent: str, scores, opponent_scores, change: int, won: bool) -> MatchPlayerStats:
    return MatchPlayerStats(
        stars=sum(s for s, _ in scores), destruction=sum(d for _, d in scores),
        opponent_stars=sum(s for s, _ in opponent_scores), opponent_destruction=sum(d for _, d in opponent_scores),
        opponent=opponent, elo_change=change, won=won,
        districts={district: MatchDistrictStats(stars=s, destruction=d) for district, (s, d) in zip(DISTRICTS, scores)},
    )


SEN, DOM = [(3, 100), (2, 91), (2, 85)], [(2, 88), (2, 94), (2, 79)]
RECORD = ResultRecordSnapshot(id="7", time=1700000000, players={
    "1": player("2", SEN, DOM, 15, True), "2": player("1", DOM, SEN, -15, False),
})
DRAFT_ID = "0123456789abcdef01234567"


def draft(edited: ResultRecordSnapshot = RECORD) -> MatchEditDraft:
    return MatchEditDraft.model_construct(
        id=PydanticObjectId(DRAFT_ID), owner_id="9", original=RECORD, edited=edited,
        names={"1": "SenFGr", "2": "Dominik"}, elos={"1": 1335, "2": 1290}, revision=0, expires_at=datetime.now(UTC),
    )


def flipped() -> ResultRecordSnapshot:
    edited = with_score(with_score(RECORD, 1, 0, "3.100"), 1, 2, "3.100")
    return with_type(with_elo_change(with_elo_change(edited, 0, -14), 1, 14), True)


def labels(rows) -> list[tuple[str, bool]]:
    return [(button.label, button.disabled) for row in rows for button in row.components if isinstance(button, ipy.Button)]


class TestMatchEdits(unittest.TestCase):
    def test_a_score_edit_recomputes_totals_and_the_winner(self):
        edited = with_score(with_score(RECORD, 1, 0, "3.100"), 1, 2, "3.100")
        sen, dom = edited.players["1"], edited.players["2"]
        self.assertEqual((dom.stars, dom.destruction, dom.won), (8, 294, True))
        self.assertEqual((sen.stars, sen.destruction, sen.won), (7, 276, False))
        self.assertEqual((sen.opponent_stars, sen.opponent_destruction), (8, 294))
        self.assertEqual((dom.opponent_stars, dom.opponent_destruction), (7, 276))
        # Elo changes are only ever set by hand.
        self.assertEqual((sen.elo_change, dom.elo_change), (15, -15))
        self.assertEqual(RECORD.players["2"].stars, 6)

    def test_equal_totals_are_a_draw(self):
        edited = with_score(RECORD, 1, 0, "3.100")
        edited = with_score(edited, 1, 2, "2.85")
        edited = with_score(edited, 1, 1, "2.91")
        self.assertEqual([stats.won for stats in edited.players.values()], [False, False])

    def test_past_timestamp_reads_unix_seconds_and_discord_timestamps(self):
        self.assertEqual(past_timestamp("1700000000", 1800000000), 1700000000)
        self.assertEqual(past_timestamp(" <t:1700000000:F> ", 1800000000), 1700000000)
        for text in ("1900000000", "0", "yesterday", "<t:abc>"):
            self.assertIsNone(past_timestamp(text, 1800000000), text)


class TestMatchEditCard(unittest.TestCase):
    def test_an_unedited_card_offers_save_disabled_delete_and_export(self):
        embed = match_edit_embed(draft())

        self.assertEqual(embed.title, "**Edit Ranked Match · 7**")
        self.assertIn(f"{WIN_EMOJI} `+15` vs. ", embed.description)
        self.assertEqual([field.name for field in embed.fields], ["**Scores**", "**Total**"])
        self.assertEqual(embed.fields[0].value.splitlines()[0], "**Wizard Valley** · `3⭐ 100%` — `2⭐ 88%`")
        self.assertEqual(embed.fields[1].value, "`7⭐ 276%` — `6⭐ 261%`")
        rows = match_edit_components(draft())
        self.assertEqual(labels(rows), [("Save", True), ("Delete", False), ("Export", False)])
        score, details = rows[0].components[0], rows[1].components[0]
        self.assertEqual(score.placeholder, "✏️ Edit a score")
        self.assertEqual([(option.label, option.value, option.description) for option in score.options][3],
                         ("Dominik · Wizard Valley", "score|1|0|2.88", "2★ 88%"))
        self.assertEqual([option.value for option in details.options],
                         ["elo|0|+15", "elo|1|-15", "time|1700000000", "type|ranked"])

    def test_an_edited_card_lists_each_change_and_offers_save_and_discard(self):
        embed = match_edit_embed(draft(flipped()))

        self.assertEqual(embed.title, "**Edit Challenge Match · 7**")
        self.assertIn(f"{LOSS_EMOJI} `-14` vs. ", embed.description)
        self.assertEqual(embed.fields[2].name, "**Changes**")
        self.assertEqual(embed.fields[2].value.splitlines(), [
            "**Dominik** · Wizard Valley `2⭐ 88%` → `3⭐ 100%`",
            "**Dominik** · Dragon Cliffs `2⭐ 79%` → `3⭐ 100%`",
            f"**SenFGr** {WIN_EMOJI} `+15` → {LOSS_EMOJI} `-14` · Elo `1335` → `1306`",
            f"**Dominik** {LOSS_EMOJI} `-15` → {WIN_EMOJI} `+14` · Elo `1290` → `1319`",
            "**Type** Ranked → Challenge",
        ])
        self.assertEqual(labels(match_edit_components(draft(flipped()))), [("Save", False), ("Discard", False)])


def component_context(custom_id: str, values=(), events=None) -> MagicMock:
    ctx = MagicMock(spec=ipy.ComponentContext)
    ctx.custom_id, ctx.values = custom_id, list(values)
    ctx.author.id = 9
    ctx.message.components = match_edit_components(draft())
    for name in ("defer", "edit_origin", "send", "send_modal"):
        setattr(ctx, name, AsyncMock(side_effect=lambda *_a, _name=name, **_k: events is not None and events.append(_name)))
    return ctx


def modal_context(custom_id: str, events: list) -> MagicMock:
    ctx = MagicMock(spec=ipy.ModalContext)
    ctx.custom_id = custom_id
    ctx.author.id = 9
    for name in ("defer", "edit", "send"):
        setattr(ctx, name, AsyncMock(side_effect=lambda *_a, _name=name, **_k: events.append(_name)))
    return ctx


class TestMatchEditCallbacks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cog = data_commands.DataCommands(MagicMock())
        self.events = []
        self.load = self.enterContext(patch.object(data_commands, "load_match_edit", AsyncMock(
            side_effect=lambda *_a: self.events.append("load") or draft())))
        self.store = self.enterContext(patch.object(data_commands, "store_match_edit", AsyncMock(
            side_effect=lambda current, edited: current.model_copy(update={"edited": edited}))))

    async def test_picking_a_score_opens_its_prefilled_modal_without_a_database_read(self):
        ctx = component_context(f"match_edit_score|{DRAFT_ID}", ["score|1|0|2.88"])

        await self.cog.match_edit_score.callback.func(self.cog, ctx)

        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual((modal.title, modal.custom_id), ("Dominik · Wizard Valley", f"match_edit_score_modal|{DRAFT_ID}|1|0"))
        self.assertEqual(modal.components[0].value, "2.88")
        self.load.assert_not_awaited()

    async def test_an_invalid_score_is_refused_before_the_card_changes(self):
        ctx = modal_context(f"match_edit_score_modal|{DRAFT_ID}|1|0", self.events)

        await self.cog.match_edit_score_modal.callback.func(self.cog, ctx, score="4.100")

        self.assertEqual(self.events, ["send"])
        self.assertTrue(ctx.send.await_args.args[0].startswith(str(ERROR_EMOJI)))
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_a_score_edit_defers_before_reading_and_redraws_the_card(self):
        ctx = modal_context(f"match_edit_score_modal|{DRAFT_ID}|1|0", self.events)

        await self.cog.match_edit_score_modal.callback.func(self.cog, ctx, score=" 3.100 ")

        self.assertEqual(self.events, ["defer", "load", "edit"])
        ctx.defer.assert_awaited_once_with(edit_origin=True)
        self.assertEqual(self.store.await_args.args[1].players["2"].districts["Wizard Valley"].destruction, 100)
        self.assertEqual(ctx.edit.await_args.args, ("@original",))
        self.assertIn("**Changes**", [field.name for field in ctx.edit.await_args.kwargs["embeds"][0].fields])

    async def test_an_expired_editor_retires_the_card(self):
        self.load.side_effect = MatchEditError("This editor expired. Run `/data edit match` again.")
        ctx = component_context(f"match_edit_discard|{DRAFT_ID}", events=self.events)

        await self.cog.match_edit_action.callback.func(self.cog, ctx)

        self.assertEqual(ctx.edit_origin.await_args.kwargs, {
            "content": f"{ERROR_EMOJI} This editor expired. Run `/data edit match` again.", "embeds": [], "components": []})

    async def test_save_defers_first_and_reports_the_saved_match(self):
        saved = draft(flipped()).model_copy(update={"original": flipped()})
        ctx = component_context(f"match_edit_save|{DRAFT_ID}", events=self.events)
        with patch.object(data_commands, "save_match_edit", AsyncMock(
                side_effect=lambda *_a: self.events.append("save") or saved)):
            await self.cog.match_edit_action.callback.func(self.cog, ctx)

        self.assertEqual(self.events, ["defer", "load", "save", "edit_origin"])
        payload = ctx.edit_origin.await_args.kwargs
        self.assertEqual(payload["content"], f"{SUCCESS_EMOJI} The match is updated.")
        self.assertEqual(labels(payload["components"]), [("Save", True), ("Delete", False), ("Export", False)])

    async def test_a_refused_save_keeps_the_edits_on_the_card(self):
        ctx = component_context(f"match_edit_save|{DRAFT_ID}", events=self.events)
        self.load.side_effect = lambda *_a: draft(flipped())
        with patch.object(data_commands, "save_match_edit", AsyncMock(side_effect=MatchEditError("Refused."))):
            await self.cog.match_edit_action.callback.func(self.cog, ctx)

        payload = ctx.edit_origin.await_args.kwargs
        self.assertEqual(payload["content"], f"{ERROR_EMOJI} Refused.")
        self.assertEqual(labels(payload["components"]), [("Save", False), ("Discard", False)])

    async def test_delete_asks_first_then_deletes_and_retires_the_card(self):
        self.assertEqual(match_edit_components(draft())[-1].components[1].custom_id, f"match_edit_delete|{DRAFT_ID}|0")
        ctx = component_context(f"match_edit_delete|{DRAFT_ID}|0", events=self.events)
        await self.cog.match_edit_delete.callback.func(self.cog, ctx)
        self.assertEqual(self.events, ["defer", "load", "edit_origin"])
        self.events.clear()
        prompt = ctx.edit_origin.await_args.kwargs
        self.assertEqual(prompt["content"], "Delete this match? Both players' Elo changes are reversed.")
        self.assertEqual(labels(prompt["components"]), [("Cancel", False), ("Confirm", False)])
        self.assertEqual(prompt["components"][0].components[1].custom_id, f"match_edit_delete_confirm|{DRAFT_ID}|0")

        ctx = component_context(f"match_edit_delete_confirm|{DRAFT_ID}|0", events=self.events)
        with patch.object(self.cog, "_delete_match", AsyncMock(return_value="deleted")) as delete:
            await self.cog.match_edit_delete_confirm.callback.func(self.cog, ctx)

        self.assertEqual(self.events[:2], ["defer", "load"])
        delete.assert_awaited_once()
        self.assertEqual(delete.await_args.args[0], "7")
        self.assertEqual(ctx.edit_origin.await_args.kwargs, {"content": "deleted", "embeds": [], "components": []})

    async def test_delete_refuses_a_prompt_or_confirmation_from_an_older_card(self):
        # A save or edit since the card was drawn moved the draft to revision 1.
        self.load.side_effect = lambda *_a: draft().model_copy(update={"revision": 1})
        for callback, custom_id in ((self.cog.match_edit_delete, f"match_edit_delete|{DRAFT_ID}|0"),
                                    (self.cog.match_edit_delete_confirm, f"match_edit_delete_confirm|{DRAFT_ID}|0")):
            ctx = component_context(custom_id, events=self.events)
            with patch.object(self.cog, "_delete_match", AsyncMock()) as delete:
                await callback.callback.func(self.cog, ctx)

            delete.assert_not_awaited()
            payload = ctx.edit_origin.await_args.kwargs
            self.assertEqual(payload["content"], f"{ERROR_EMOJI} The card changed. Review it, then delete again.")
            self.assertEqual(labels(payload["components"]), [("Save", True), ("Delete", False), ("Export", False)])

    async def test_a_card_applies_one_edit_at_a_time(self):
        first_loaded, release = asyncio.Event(), asyncio.Event()

        async def slow_load(*_args):
            self.events.append("load")
            if not first_loaded.is_set():
                first_loaded.set()
                await release.wait()
            return draft()

        self.load.side_effect = slow_load
        first = modal_context(f"match_edit_score_modal|{DRAFT_ID}|1|0", self.events)
        second = modal_context(f"match_edit_score_modal|{DRAFT_ID}|1|1", self.events)
        task = asyncio.create_task(self.cog.match_edit_score_modal.callback.func(self.cog, first, score="3.100"))
        await first_loaded.wait()
        later = asyncio.create_task(self.cog.match_edit_score_modal.callback.func(self.cog, second, score="3.100"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(task, later)

        # The second submission reads the draft only after the first one's card is drawn.
        self.assertEqual(self.events, ["defer", "load", "defer", "edit", "load", "edit"])

    async def test_export_sends_the_saved_match_as_json(self):
        ctx = component_context(f"match_edit_export|{DRAFT_ID}", events=self.events)
        record = MagicMock(id="7")
        record.model_dump.return_value = {"id": "7", "players": {}}
        with patch.object(data_commands, "RecordedMatch") as model:
            model.find_one = AsyncMock(return_value=record)
            await self.cog.match_edit_export.callback.func(self.cog, ctx)

        self.assertEqual(self.events[:2], ["defer", "load"])
        upload = ctx.send.await_args.kwargs["file"]
        self.assertEqual(upload.file_name, "7.json")
        with upload.open_file() as stream:
            self.assertEqual(json.loads(stream.read()), {"id": "7", "players": {}})


if __name__ == "__main__":
    unittest.main()
