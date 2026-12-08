"""After an inventory pick opens the use form, the panel is redrawn without the pick's own interaction token."""
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

import interactions as ipy

import elo_bot.discord.panel_tokens as panel_tokens
import elo_bot.extensions.tokens as tokens_module
from elo_bot.discord.panel_tokens import TOKEN_LIFETIME
from elo_bot.extensions.tokens import TokenCommands

OWNER = 111
PANEL = 900
KEY = "a" * 32


class TestUseFormRedraw(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(panel_tokens._tokens, clear=True))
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
        return token

    async def test_public_inventory_is_redrawn_through_the_channel_after_the_form_opens(self) -> None:
        order = MagicMock()
        ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "pick-token", hidden=False,
                             values=["queue_priority_pro"])
        order.attach_mock(ctx.send_modal, "send_modal")
        order.attach_mock(self.channel_edit, "channel_edit")

        await self.cog.token_item_control.callback.func(self.cog, ctx)

        self.assertEqual([entry[0] for entry in order.mock_calls], ["send_modal", "channel_edit"])
        self.assertEqual(self.channel_edit.await_args, call(ctx.message, embed=self.embed, components=self.controls))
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

    async def test_the_forms_own_submission_becomes_the_panels_token(self) -> None:
        await self.open_hidden_inventory("slash-token")
        submit = MagicMock(spec=ipy.ModalContext, custom_id=f"tokenuse|queue_priority_pro|{OWNER}|0",
                           token="submit-token", defer=AsyncMock(), edit=AsyncMock(), send=AsyncMock())
        submit.author.id = OWNER
        submit.message = MagicMock(id=PANEL, flags=ipy.MessageFlags.EPHEMERAL)
        with patch.object(self.cog, "_use_items", new=AsyncMock(return_value="Activated")):
            await self.cog.token_use_form.callback.func(self.cog, submit, "1", None)
        # The submission still redraws through its own response.
        submit.edit.assert_awaited_once_with(submit.message, content="Activated", embed=self.embed,
                                             components=self.controls)

        await self.pick("pick-token", hidden=True)
        self.assertEqual(self.patched_token(), "submit-token")

    async def test_without_a_live_token_the_picks_own_edit_is_tried_and_logged(self) -> None:
        await self.open_hidden_inventory("slash-token")
        self.clock += TOKEN_LIFETIME
        failure = ipy.errors.HTTPException(MagicMock(status=404, reason="Unknown Webhook"))

        with self.assertLogs(level="WARNING") as logs:
            ctx = self.component(f"tokenitems|pick|{OWNER}|inventory|0|{KEY}", "pick-token", hidden=True,
                                 values=["queue_priority_pro"])
            ctx.edit.side_effect = failure
            await self.cog.token_item_control.callback.func(self.cog, ctx)

        ctx.send_modal.assert_awaited_once()
        ctx.edit.assert_awaited_once_with(ctx.message, embed=self.embed, components=self.controls)
        self.http.edit_interaction_message.assert_not_awaited()
        self.assertEqual(panel_tokens._tokens, {})
        self.assertTrue(any("No interaction token can redraw" in line for line in logs.output))
        self.assertTrue(any("redraw after the use form failed: HTTPException" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
