"""After an inventory pick opens the use form, the panel is redrawn without the pick's own interaction token."""
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

import interactions as ipy

import elo_bot.discord.panel_tokens as panel_tokens
import elo_bot.extensions.tokens as tokens_module
from elo_bot.config.emojis import IMPORTANT_EMOJI
from elo_bot.discord.panel_tokens import TOKEN_LIFETIME
from elo_bot.extensions.tokens import TokenCommands

OWNER = 111
PANEL = 900
KEY = "a" * 32


class TestUseFormRedraw(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(panel_tokens._tokens, clear=True))
        self.enterContext(patch.dict(panel_tokens._latest_claims, clear=True))
        self.clock = 1000.0
        self.enterContext(patch.object(panel_tokens, "_now", new=lambda: self.clock))
        self.cog = TokenCommands(MagicMock())
        self.wallet = MagicMock(inventory={"queue_priority_pro": 2})
        self.embed, self.controls = ipy.Embed(title="**Tokens Inventory**"), [MagicMock()]
        self.cog._wallet = AsyncMock(return_value=self.wallet)
        self.cog._item_view = AsyncMock(return_value=(self.embed, self.controls))
        self.channel_edit = self.enterContext(patch.object(tokens_module, "edit_channel_message", new=AsyncMock()))
        self.http = MagicMock(edit_interaction_message=AsyncMock())

    def component(self, custom_id: str, token: str, *, hidden: bool, values=()) -> MagicMock:
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=custom_id, token=token, values=list(values),
                        send=AsyncMock(), send_modal=AsyncMock(), edit=AsyncMock(), defer=AsyncMock(),
                        edit_origin=AsyncMock())
        ctx.author.id = OWNER
        ctx.message = MagicMock(id=PANEL, flags=ipy.MessageFlags.EPHEMERAL if hidden else ipy.MessageFlags.NONE)
        ctx.client = MagicMock(http=self.http)
        ctx.client.app.id = 42
        return ctx

    async def pick(self, token: str, *, hidden: bool) -> MagicMock:
        ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", token, hidden=hidden,
                             values=["queue_priority_pro"])
        await self.cog.token_item_control.callback.func(self.cog, ctx)
        ctx.send_modal.assert_awaited_once()
        return ctx

    async def open_hidden_inventory(self, token: str) -> None:
        ctx = MagicMock(spec=ipy.SlashContext, token=token, defer=AsyncMock(),
                        send=AsyncMock(return_value=MagicMock(id=PANEL)))
        ctx.author.id = OWNER
        await self.cog.tokens_inventory.callback.func(self.cog, ctx, hidden=True)

    def patched_token(self) -> str:
        payload, app_id, token, message = self.http.edit_interaction_message.await_args.args
        self.assertEqual((app_id, message), (42, "@original"))
        self.assertEqual(payload["embeds"], [self.embed.to_dict()])
        # A status line such as the refresh notice is cleared by the redraw.
        self.assertEqual(payload["content"], "")
        return token

    async def test_public_inventory_is_redrawn_through_the_channel_after_the_form_opens(self) -> None:
        order = MagicMock()
        ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "pick-token", hidden=False,
                             values=["queue_priority_pro"])
        order.attach_mock(ctx.send_modal, "send_modal")
        order.attach_mock(self.channel_edit, "channel_edit")

        await self.cog.token_item_control.callback.func(self.cog, ctx)

        self.assertEqual([entry[0] for entry in order.mock_calls], ["send_modal", "channel_edit"])
        self.assertEqual(self.channel_edit.await_args, call(ctx.message, content="", embed=self.embed,
                                                     components=self.controls))
        self.http.edit_interaction_message.assert_not_awaited()
        ctx.edit.assert_not_awaited()

    async def test_hidden_inventory_uses_the_newest_token_that_drew_the_panel(self) -> None:
        await self.open_hidden_inventory("slash-token")

        pick = await self.pick("pick-token", hidden=True)
        self.assertEqual(self.patched_token(), "slash-token")
        pick.edit.assert_not_awaited()
        self.channel_edit.assert_not_awaited()

        page = self.component(f"tokenitems|page|{OWNER}|inventory|0|{KEY}", "page-token", hidden=True)
        await self.cog.token_item_control.callback.func(self.cog, page)
        page.edit_origin.assert_awaited_once()
        await self.pick("second-pick-token", hidden=True)
        self.assertEqual(self.patched_token(), "page-token")

    def submission(self, *, hidden: bool = True) -> MagicMock:
        submit = MagicMock(spec=ipy.ModalContext, custom_id=f"tokenuse|queue_priority_pro|{OWNER}|0",
                           token="submit-token", defer=AsyncMock(), edit=AsyncMock(), send=AsyncMock())
        submit.author.id = OWNER
        submit.message = MagicMock(id=PANEL, flags=ipy.MessageFlags.EPHEMERAL if hidden else ipy.MessageFlags.NONE)
        return submit

    async def submit_form(self, submit: MagicMock) -> None:
        with patch.object(self.cog, "_use_items", new=AsyncMock(return_value="Activated")):
            await self.cog.token_use_form.callback.func(self.cog, submit, "1", None)

    async def test_the_forms_own_submission_becomes_the_panels_token(self) -> None:
        await self.open_hidden_inventory("slash-token")
        submit = self.submission()
        await self.submit_form(submit)
        # The submission still redraws through its own response.
        submit.edit.assert_awaited_once_with(submit.message, content="Activated", embed=self.embed,
                                             components=self.controls)

        await self.pick("pick-token", hidden=True)
        self.assertEqual(self.patched_token(), "submit-token")

    async def test_a_form_submitted_while_the_pick_waits_keeps_its_newer_redraw(self) -> None:
        # The pick drew its view before the form opened; a form submitted before the pick's own redraw runs
        # drew a newer panel, so the pick must not put the older view back over it.
        for hidden in (True, False):
            with self.subTest(hidden=hidden):
                self.http.edit_interaction_message.reset_mock()
                self.channel_edit.reset_mock()
                if hidden:
                    await self.open_hidden_inventory("slash-token")
                submit = self.submission(hidden=hidden)
                ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "pick-token", hidden=hidden,
                                     values=["queue_priority_pro"])

                async def submitted_while_opening(*_, submit=submit) -> None:
                    await self.submit_form(submit)

                ctx.send_modal.side_effect = submitted_while_opening

                await self.cog.token_item_control.callback.func(self.cog, ctx)

                submit.edit.assert_awaited_once_with(submit.message, content="Activated", embed=self.embed,
                                                     components=self.controls)
                self.http.edit_interaction_message.assert_not_awaited()
                self.channel_edit.assert_not_awaited()

    async def test_a_redraw_in_flight_lands_before_the_forms_receipt(self) -> None:
        # The pick's redraw was already sent when the form was submitted; the receipt must not land under it.
        await self.open_hidden_inventory("slash-token")
        order, sent, release = [], asyncio.Event(), asyncio.Event()

        async def slow_redraw(*_args) -> None:
            order.append("redraw sent")
            sent.set()
            await release.wait()
            order.append("redraw landed")

        self.http.edit_interaction_message.side_effect = slow_redraw
        submit = self.submission()
        submit.edit.side_effect = lambda *_a, **_k: order.append("receipt")
        pick = asyncio.create_task(self.pick("pick-token", hidden=True))
        await sent.wait()
        form = asyncio.create_task(self.submit_form(submit))
        for _ in range(5):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(pick, form)

        self.assertEqual(order, ["redraw sent", "redraw landed", "receipt"])

    async def test_without_a_live_token_the_panel_refreshes_and_the_next_pick_opens_the_form(self) -> None:
        await self.open_hidden_inventory("slash-token")
        self.clock += TOKEN_LIFETIME

        refresh = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "refresh-token", hidden=True,
                                 values=["queue_priority_pro"])
        await self.cog.token_item_control.callback.func(self.cog, refresh)

        refresh.send_modal.assert_not_awaited()
        refresh.edit.assert_not_awaited()
        refresh.defer.assert_awaited_once_with(edit_origin=True)
        refresh.edit_origin.assert_awaited_once_with(
            content=f"{IMPORTANT_EMOJI} This panel was refreshed. Pick the item again to use it.",
            embed=self.embed, components=self.controls)
        self.http.edit_interaction_message.assert_not_awaited()
        self.assertEqual(panel_tokens.panel_token(PANEL), "refresh-token")

        second = await self.pick("second-pick-token", hidden=True)
        self.assertEqual(self.patched_token(), "refresh-token")
        second.edit.assert_not_awaited()
        second.edit_origin.assert_not_awaited()

    async def stalled(self, dependency: str, ctx: MagicMock, acknowledged: AsyncMock) -> None:
        """Run the pick while `dependency` stalls; Discord's 3 seconds need the acknowledgement first."""
        release, reached = asyncio.Event(), asyncio.Event()
        answer = getattr(self.cog, dependency).return_value

        async def stall(*_args, **_kwargs):
            reached.set()
            await release.wait()
            return answer

        getattr(self.cog, dependency).side_effect = stall
        pick = asyncio.create_task(self.cog.token_item_control.callback.func(self.cog, ctx))
        await reached.wait()
        acknowledged.assert_awaited_once()
        release.set()
        await pick

    async def test_the_form_answers_the_pick_before_the_panel_is_drawn(self) -> None:
        await self.open_hidden_inventory("slash-token")
        ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "pick-token", hidden=True,
                             values=["queue_priority_pro"])
        await self.stalled("_item_view", ctx, ctx.send_modal)
        self.assertEqual(self.patched_token(), "slash-token")

    async def test_an_expired_panel_is_acknowledged_before_the_wallet_is_read(self) -> None:
        await self.open_hidden_inventory("slash-token")
        self.clock += TOKEN_LIFETIME
        ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "refresh-token", hidden=True,
                             values=["queue_priority_pro"])
        await self.stalled("_wallet", ctx, ctx.defer)
        ctx.defer.assert_awaited_once_with(edit_origin=True)
        ctx.edit_origin.assert_awaited_once()

if __name__ == "__main__":
    unittest.main()
