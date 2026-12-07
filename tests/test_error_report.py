import io
import unittest
from contextlib import redirect_stderr
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.app import errors
from elo_bot.discord import runtime


class TestErrorReport(unittest.IsolatedAsyncioTestCase):
    async def test_long_player_report_reaches_owner_and_bug_report_channel(self) -> None:
        error = RuntimeError("x" * 5000 + "TAIL")
        ctx = MagicMock(spec=ipy.ComponentContext, send=AsyncMock(), kwargs={}, custom_id="store-bases", id=7,
                        responded=False, deferred=False)
        ctx.author.mention = "<@1>"
        ctx.author.id = 1
        response = MagicMock(edit_origin=AsyncMock(), defer=AsyncMock())
        channel = MagicMock(spec=ipy.GuildText)
        bot = MagicMock(
            wait_for_component=AsyncMock(return_value=SimpleNamespace(ctx=response)),
            fetch_channel=AsyncMock(return_value=channel),
        )
        bot.owner.send = AsyncMock()
        with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()):
            await errors.report_error(ctx, error)

        dm = bot.owner.send.await_args.kwargs
        self.assertIs(bot.wait_for_component.await_args.kwargs["messages"], ctx.send.return_value)
        self.assertLessEqual(len(dm["embed"].description), 4096)
        self.assertIn("TAIL", dm["embed"].description)
        self.assertTrue(dm["embed"].description.endswith("\n```"))
        self.assertEqual(dm["components"].label, "Respond")
        response.defer.assert_awaited_once_with(edit_origin=True)
        self.assertIn("Thanks for reporting the bug", response.edit_origin.await_args.kwargs["content"])
        self.assertEqual(response.edit_origin.await_args.kwargs["components"], [])
        bot.fetch_channel.assert_awaited_once_with(1566842840716152962)
        channel.send.assert_awaited_once()
        copy = channel.send.await_args.kwargs
        self.assertEqual(copy["embed"].to_dict(), dm["embed"].to_dict())
        self.assertNotIn("components", copy)

    async def test_automatic_errors_reach_owner_and_bug_report_channel(self) -> None:
        for handler in (errors.on_error, errors.on_autocomplete_error):
            with self.subTest(handler=handler.callback.__name__):
                channel = MagicMock(spec=ipy.GuildText)
                bot = MagicMock(fetch_channel=AsyncMock(return_value=channel))
                bot.owner.send = AsyncMock()
                event = MagicMock(
                    ctx=MagicMock(send=AsyncMock()),
                    error=ValueError("Field value cannot exceed 1024 characters"),
                )
                with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()):
                    await handler.callback(event)

                bot.owner.send.assert_awaited_once()
                dm = bot.owner.send.await_args.kwargs
                self.assertIn(str(event.error), dm["embed"].description)
                self.assertTrue(dm["silent"])
                bot.fetch_channel.assert_awaited_once_with(1566842840716152962)
                channel.send.assert_awaited_once()
                self.assertEqual(channel.send.await_args.kwargs["embed"].to_dict(), dm["embed"].to_dict())

    async def test_bug_report_is_confirmed_only_after_a_delivery(self) -> None:
        for channel_accepts in (True, False):
            with self.subTest(channel_accepts=channel_accepts):
                ctx = MagicMock(spec=ipy.ComponentContext, send=AsyncMock(), kwargs={}, custom_id="store-bases", id=7,
                        responded=False, deferred=False)
                ctx.author.mention = "<@1>"
                ctx.author.id = 1
                response = MagicMock(edit_origin=AsyncMock(), defer=AsyncMock())
                channel = MagicMock(spec=ipy.GuildText)
                if not channel_accepts:
                    channel.send.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
                bot = MagicMock(
                    wait_for_component=AsyncMock(return_value=SimpleNamespace(ctx=response)),
                    fetch_channel=AsyncMock(return_value=channel),
                )
                bot.owner.send = AsyncMock(side_effect=ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden")))
                with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()), \
                        self.assertLogs(level="ERROR"):
                    if channel_accepts:
                        await errors.report_error(ctx, RuntimeError("boom"))
                    else:
                        with self.assertRaises(RuntimeError):
                            await errors.report_error(ctx, RuntimeError("boom"))

                channel.send.assert_awaited_once()
                outcome = response.edit_origin.await_args.kwargs
                self.assertEqual(outcome["components"], [])
                self.assertEqual("Thanks for reporting the bug" in outcome["content"], channel_accepts)

    async def test_unused_report_button_is_retired_when_it_expires(self) -> None:
        # Without this, the expired button stays clickable and Discord answers "This interaction failed".
        ctx = MagicMock(spec=ipy.ComponentContext, send=AsyncMock(), edit=AsyncMock(), kwargs={}, custom_id="x", id=7,
                        responded=False, deferred=False)
        bot = MagicMock(wait_for_component=AsyncMock(side_effect=TimeoutError))
        with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()):
            await errors.report_error(ctx, RuntimeError("boom"))

        ctx.edit.assert_awaited_once()
        self.assertIs(ctx.edit.await_args.args[0], ctx.send.return_value)
        self.assertEqual(ctx.edit.await_args.kwargs["components"], [])

    async def test_rejected_channel_post_is_logged_and_preserves_the_owner_dm(self) -> None:
        channel = MagicMock(spec=ipy.GuildText)
        channel.send.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        bot = MagicMock(fetch_channel=AsyncMock(return_value=channel))
        bot.owner.send = AsyncMock()
        event = MagicMock(error=ValueError("Synthetic error"))
        with patch.object(runtime, "bot", bot, create=True), redirect_stderr(io.StringIO()) as log:
            await errors.on_error.callback(event)

        channel.send.assert_awaited_once()
        bot.owner.send.assert_awaited_once()
        self.assertIn("Synthetic error", bot.owner.send.await_args.kwargs["embed"].description)
        self.assertIn("1566842840716152962", log.getvalue())
