import unittest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import coc
import interactions as ipy

from elo_bot.app import errors
from elo_bot.config.emojis import ERROR_EMOJI


class TestCommandErrorHandler(unittest.IsolatedAsyncioTestCase):
    handlers = ((errors.on_command_error, errors),)

    async def test_coc_relogin_preserves_old_client_until_the_replacement_logs_in(self) -> None:
        error = coc.errors.Forbidden(MagicMock(status=403), {})
        event = MagicMock(ctx=MagicMock(spec=ipy.SlashContext), error=error)

        for failure in (RuntimeError("login failed"), None):
            with self.subTest(failure=failure):
                old = MagicMock(close=AsyncMock())
                bot = MagicMock(coc_client=old, coc_client_lock=asyncio.Lock())
                replacement = MagicMock()

                async def login(*_credentials):
                    self.assertTrue(bot.coc_client_lock.locked())
                    self.assertIs(bot.coc_client, old)
                    old.close.assert_not_awaited()
                    if failure:
                        raise failure

                async def close():
                    self.assertIs(bot.coc_client, replacement)

                replacement.login = AsyncMock(side_effect=login)
                old.close.side_effect = close
                with patch.object(errors.runtime, "bot", bot, create=True), \
                        patch.object(errors.runtime, "VERSION", next(iter(errors.COC_API_KEYS)), create=True), \
                        patch.object(errors, "PlayerNameCachingClient", return_value=replacement):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, "login failed"):
                            await errors.on_command_error.callback(event)
                        self.assertIs(bot.coc_client, old)
                        old.close.assert_not_awaited()
                    else:
                        await errors.on_command_error.callback(event)
                        self.assertIs(bot.coc_client, replacement)
                        old.close.assert_awaited_once()

    async def test_max_concurrency_message_describes_limit_and_bucket(self) -> None:
        for handler, module in self.handlers:
            for bucket, label in (
                    (ipy.Buckets.USER, "user"),
                    (ipy.Buckets.GUILD, "guild"),
                    (ipy.Buckets.CHANNEL, "channel"),
                    (ipy.Buckets.MEMBER, "member"),
                    (ipy.Buckets.CATEGORY, "category"),
                    (ipy.Buckets.ROLE, "role"),
                    (ipy.Buckets.DEFAULT, "user"),
            ):
                with self.subTest(handler=handler.callback.__module__, bucket=bucket):
                    ctx = MagicMock(spec=ipy.SlashContext)
                    ctx.send = AsyncMock()
                    max_concurrency = ipy.MaxConcurrency(2, bucket)
                    error = ipy.errors.MaxConcurrencyReached(MagicMock(), max_concurrency)
                    event = MagicMock(ctx=ctx, error=error)

                    with patch.object(module, "report_error", new_callable=AsyncMock) as report_error:
                        await handler.callback(event)

                    message = ctx.send.await_args.args[0].lower()
                    self.assertTrue(message.startswith(str(ERROR_EMOJI)))
                    self.assertIn("2 time(s)", message)
                    self.assertIn(f"per {label}", message)
                    self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
                    report_error.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
