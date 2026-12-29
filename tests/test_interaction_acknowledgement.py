import io
import time
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.app import errors
from elo_bot.discord import runtime
from elo_bot.discord.interactions import reply_privately
from elo_bot.extensions import embed as embed_extension
from elo_bot.extensions.base import listing
from elo_bot.core.finals import FinalError
from elo_bot.extensions.final import checks, roster, views
from elo_bot.extensions.match import result_store
from elo_bot.extensions.base.search import BaseSearchCommands
from elo_bot.features.matches import controls

EPHEMERAL = ipy.MessageFlags.EPHEMERAL


class TestInteractionAcknowledgement(unittest.IsolatedAsyncioTestCase):
    """Real SDK contexts with only Discord's HTTP layer mocked, so response routing is the SDK's own."""

    def context(self, kind: type[ipy.ComponentContext] | type[ipy.ModalContext]):
        client = MagicMock()
        client.app.id = 42
        message = MagicMock(spec=ipy.Message, id=5, _channel_id=900, embeds=[ipy.Embed(title="Match")])
        client.cache.get_message.return_value = message
        client.cache.place_message_data.return_value = message
        for name in ("post_initial_response", "post_followup", "edit_interaction_message"):
            setattr(client.http, name, AsyncMock(return_value=None))
        client.http.get_interaction_message = AsyncMock(return_value={"id": "5", "channel_id": "900"})
        ctx = kind(client=client)
        ctx.token, ctx.id, ctx.channel_id, ctx.message_id = "token", 1, 900, 5
        if kind is ipy.ModalContext:
            ctx.edit_origin = False  # set by ModalContext.from_dict, which a direct construction skips
        return ctx, client.http

    @staticmethod
    async def invoke(cog_class, name: str, ctx, **attributes) -> None:
        cog = object.__new__(cog_class)  # skip Extension.__new__, which registers the cog with a client
        cog.__dict__.update(attributes)
        # interactions.py binds callbacks to the newest cog instance, which other test modules create.
        callback = getattr(cog_class, name).callback
        await getattr(callback, "func", callback)(cog, ctx)

    def edits(self, http) -> list[dict]:
        return [call.kwargs.get("payload") or call.args[0] for call in http.edit_interaction_message.await_args_list]

    def responses(self, http) -> dict[str, list[tuple[int | None, int | None]]]:
        def shape(call):
            payload = call.args[0] if call.args else call.kwargs["payload"]
            return payload.get("type"), payload.get("data", payload).get("flags")
        return {name: [shape(call) for call in getattr(http, name).await_args_list]
                for name in ("post_initial_response", "post_followup", "edit_interaction_message")}

    async def test_outdated_control_answers_privately_before_retiring_the_public_message(self) -> None:
        for kind in (ipy.ComponentContext, ipy.ModalContext):
            for deferred in (False, True):
                with self.subTest(context=kind.__name__, deferred=deferred):
                    ctx, http = self.context(kind)
                    if deferred:
                        await ctx.defer(ephemeral=True)
                    answered_before_edit = []

                    async def retire(_message, **kwargs) -> None:
                        answered_before_edit.append(ctx.responded)
                        self.assertEqual(kwargs["components"], [])

                    with patch.object(controls, "edit_channel_message", new=AsyncMock(side_effect=retire)):
                        await controls.reject_outdated_match_control(ctx)
                    self.assertEqual(answered_before_edit, [True])
                    expected = {
                        "post_initial_response": [(ipy.CallbackType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE, EPHEMERAL)]
                        if deferred else [(ipy.CallbackType.CHANNEL_MESSAGE_WITH_SOURCE, EPHEMERAL)],
                        "post_followup": [],
                        "edit_interaction_message": [(None, EPHEMERAL)] if deferred else [],
                    }
                    self.assertEqual(self.responses(http), expected)

    async def test_expired_search_retires_button_controls_then_replies_in_a_private_followup(self) -> None:
        cog = BaseSearchCommands.__new__(BaseSearchCommands)
        cog._similarity = MagicMock(sessions={})
        for kind, page, expected in (
                (ipy.ComponentContext, None, {
                    "post_initial_response": [(ipy.CallbackType.UPDATE_MESSAGE, None)],
                    "post_followup": [(None, EPHEMERAL)], "edit_interaction_message": []}),
                (ipy.ModalContext, "2", {
                    "post_initial_response": [(ipy.CallbackType.CHANNEL_MESSAGE_WITH_SOURCE, EPHEMERAL)],
                    "post_followup": [], "edit_interaction_message": []}),
        ):
            with self.subTest(context=kind.__name__):
                ctx, http = self.context(kind)
                ctx.custom_id = "base_similar|expired|next"
                await cog._navigate_similar_page(ctx, page_number=page)
                self.assertEqual(self.responses(http), expected)
                ctx.message.edit.assert_not_called()

    async def test_private_reply_never_edits_the_clicked_message(self) -> None:
        # Pins interactions.py behaviour: after an edit-origin defer or an edit_origin answer, ctx.send edits the
        # clicked message or posts publicly, so reply_privately must switch to a private follow-up.
        deferred_reply = [(ipy.CallbackType.DEFERRED_CHANNEL_MESSAGE_WITH_SOURCE, EPHEMERAL)]
        silent = [(ipy.CallbackType.DEFERRED_UPDATE_MESSAGE, None)]
        for kind, acknowledge, expected in (
                (ipy.ComponentContext, None, {
                    "post_initial_response": [(ipy.CallbackType.CHANNEL_MESSAGE_WITH_SOURCE, EPHEMERAL)],
                    "post_followup": [], "edit_interaction_message": []}),
                (ipy.ComponentContext, {"ephemeral": True}, {
                    "post_initial_response": deferred_reply, "post_followup": [],
                    "edit_interaction_message": [(None, EPHEMERAL)]}),
                (ipy.ComponentContext, {"edit_origin": True}, {
                    "post_initial_response": silent, "post_followup": [(None, EPHEMERAL)],
                    "edit_interaction_message": []}),
                (ipy.ModalContext, {"edit_origin": True}, {
                    "post_initial_response": silent, "post_followup": [(None, EPHEMERAL)],
                    "edit_interaction_message": []}),
        ):
            with self.subTest(context=kind.__name__, acknowledge=acknowledge):
                ctx, http = self.context(kind)
                if acknowledge is not None:
                    await ctx.defer(**acknowledge)
                await reply_privately(ctx, "Refused.")
                self.assertEqual(self.responses(http), expected)

    async def test_error_after_a_silent_acknowledgement_does_not_overwrite_the_clicked_message(self) -> None:
        for listener, kind in ((errors.on_component_error, ipy.ComponentContext),
                               (errors.on_modal_error, ipy.ModalContext)):
            for error in (ipy.errors.CommandCheckFailure(MagicMock(), len, MagicMock()), RuntimeError("boom")):
                with self.subTest(listener=listener.callback.__name__, error=type(error).__name__):
                    ctx, http = self.context(kind)
                    ctx.custom_id, ctx.kwargs = "control", {}
                    await ctx.defer(edit_origin=True)
                    bot = MagicMock(wait_for_component=AsyncMock(side_effect=TimeoutError))
                    with patch.object(runtime, "bot", bot, create=True), patch.object(errors, "log_error_traceback"):
                        await listener.callback(MagicMock(ctx=ctx, error=error))
                    responses = self.responses(http)
                    self.assertEqual(responses["post_followup"], [(None, EPHEMERAL)])
                    edited = [call.kwargs.get("message_id", "@original")
                              for call in http.edit_interaction_message.await_args_list]
                    self.assertNotIn("@original", edited, "the clicked message must stay untouched")

    async def test_unknown_channel_stops_private_bug_prompt_without_masking_component_error(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        await ctx.defer(edit_origin=True)
        event = ipy.events.ComponentError(ctx=ctx, error=RuntimeError("component failed"))
        http.post_followup.side_effect = ipy.errors.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"), "Unknown Channel", discord_code=10003,
        )
        bot = MagicMock(wait_for_component=AsyncMock(side_effect=TimeoutError))
        with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()) as log:
            try:
                await errors.on_component_error.callback(event)
            except ipy.errors.HTTPException as exc:
                self.fail(f"Private prompt failure escaped the component listener: {exc}")

        self.assertIn(str(event.error), log.getvalue())
        self.assertIn("Unknown Channel", log.getvalue())
        self.assertEqual(self.responses(http)["post_followup"], [(None, EPHEMERAL)])
        bot.wait_for_component.assert_not_awaited()
        http.edit_interaction_message.assert_not_awaited()
        ctx.message.edit.assert_not_called()

    async def test_unrelated_private_prompt_failure_propagates(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        await ctx.defer(edit_origin=True)
        failure = ipy.errors.HTTPException(
            SimpleNamespace(status=400, reason="Bad Request"), "Invalid Form Body", discord_code=50035,
        )
        http.post_followup.side_effect = failure
        event = ipy.events.ComponentError(ctx=ctx, error=RuntimeError("component failed"))
        with redirect_stderr(io.StringIO()), self.assertRaises(ipy.errors.HTTPException) as raised:
            await errors.on_component_error.callback(event)
        self.assertIs(raised.exception, failure)

    async def test_base_list_select_with_no_result_answers_privately_and_keeps_the_list(self) -> None:
        state = ("Golem Quarry", 0, "Any", "Any", "best")
        for name in ("base_list_district_select", "base_list_quality_select", "base_list_sort_select"):
            with self.subTest(select=name):
                ctx, http = self.context(ipy.ComponentContext)
                ctx.values = ["Golem Quarry"]
                with patch.object(listing, "_owns_base_list", return_value=True), \
                        patch.object(listing, "_parse_base_list_state", return_value=state), \
                        patch.object(listing, "visible_bases"), \
                        patch.object(listing, "_one_listed_base", new=AsyncMock(return_value=(None, 0))):
                    await self.invoke(listing.BaseListCommands, name, ctx, bot=MagicMock())
                self.assertEqual(self.responses(http), {
                    "post_initial_response": [(ipy.CallbackType.DEFERRED_UPDATE_MESSAGE, None)],
                    "post_followup": [(None, EPHEMERAL)], "edit_interaction_message": []})

    async def test_store_result_on_an_ended_match_refuses_privately(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        ctx.custom_id = "match_result_store|TOKEN|0"
        ctx.message.components = []
        with patch.object(result_store, "Match", MagicMock(find_one=AsyncMock(return_value=None))):
            await self.invoke(result_store.MatchResultStoreCommands, "result_store_button", ctx)
        self.assertEqual(self.responses(http), {
            "post_initial_response": [(ipy.CallbackType.UPDATE_MESSAGE, None)],
            "post_followup": [(None, EPHEMERAL)], "edit_interaction_message": []})

    async def test_support_pick_updates_the_private_picker(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        ctx.values = ["Elo Manager"]
        threads = SimpleNamespace(threads=[SimpleNamespace(name=ctx.author.username, mention="<#7>")])
        channel = MagicMock(fetch_all_threads=AsyncMock(return_value=threads))
        await self.invoke(embed_extension.EmbedCommands, "support_select", ctx,
                          _bot=MagicMock(fetch_channel=AsyncMock(return_value=channel)))
        self.assertEqual(self.responses(http)["post_initial_response"],
                         [(ipy.CallbackType.DEFERRED_UPDATE_MESSAGE, None)])
        self.assertEqual(self.edits(http)[-1]["components"], [])

    async def test_closed_opponent_pick_retires_the_pick_controls(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        ctx.custom_id, ctx.guild_id = f"finalpick|{'a' * 24}|1|0|7", None
        ctx.client.cache.get_member.return_value = MagicMock(id=5)
        picks = SimpleNamespace(generation=1, seeds=["5"], turns=[SimpleNamespace(deadline=int(time.time()) + 60)])
        with patch.object(roster.EloFinal, "get", new=AsyncMock(return_value=SimpleNamespace(opponent_picks=picks))), \
                patch.object(roster, "pick_turn", return_value=0), \
                patch.object(roster, "available_opponents", return_value={"7"}), \
                patch.object(roster, "save_pick", new=AsyncMock(return_value=False)):
            await self.invoke(roster.Roster, "final_opponent_pick", ctx)
        edited = self.edits(http)
        self.assertEqual(len(edited), 1)
        self.assertIn("This pick is closed.", edited[0]["content"])
        self.assertEqual(edited[0]["components"], [])

    async def test_answer_to_a_deleted_invitation_retires_the_dm(self) -> None:
        # Regression: a deleted invitation answered privately and left Accept and Decline live on the DM.
        ctx, http = self.context(ipy.ComponentContext)
        ctx.custom_id = "finalinvite|accept|0123456789abcdef01234567"
        with patch.object(roster.FinalInvitation, "get", new=AsyncMock(return_value=None)):
            await self.invoke(roster.Roster, "final_invitation_answer", ctx)
        self.assertEqual(self.responses(http)["post_initial_response"], [(ipy.CallbackType.UPDATE_MESSAGE, None)])
        retired = http.post_initial_response.await_args.args[0]["data"]
        self.assertIn("This invitation no longer exists.", retired["content"])
        self.assertEqual(retired["components"], [])

    async def test_profile_season_switch_error_keeps_the_profile(self) -> None:
        ctx, http = self.context(ipy.ComponentContext)
        ctx.client.cache.get_member.return_value = ctx.client.cache.get_user.return_value = MagicMock(id=5)
        ctx.custom_id, ctx.values = "finalprofile|5|9", ["6"]
        with patch.object(checks, "final_member", new=AsyncMock()):
            await self.invoke(views.Views, "final_profile_navigation", ctx,
                              _edition=AsyncMock(side_effect=FinalError("There is no Season 6 Final.")))
        self.assertEqual(self.responses(http), {
            "post_initial_response": [(ipy.CallbackType.DEFERRED_UPDATE_MESSAGE, None)],
            "post_followup": [(None, EPHEMERAL)], "edit_interaction_message": []})


if __name__ == "__main__":
    unittest.main()
