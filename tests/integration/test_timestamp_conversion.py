from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import interactions as ipy
from anyio import fail_after

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db.timestamp_models import TimestampPreference
from tests.integration._timestamp_fixture import MESSAGE_PERMISSIONS, TimestampMongoCase


def stamp(day: int, hour: int, style: str) -> str:
    return f"<t:{int(datetime(2026, 11, day, hour, tzinfo=UTC).timestamp())}:{style}>"


def buttons(reply) -> list[str]:
    return [button["label"] for row in reply["components"] for button in row["components"]]


class TestConvertTimes(TimestampMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.enterContext(patch("elo_bot.extensions.timestamp._posted_previews", set()))

    async def test_authors_saved_zone_converts_privately_then_posts_the_same_lines_as_a_silent_reply(self):
        await TimestampPreference(id=21, zone="Europe/Berlin").insert()
        message = self.chat_message("How about Friday 22:00 UTC? Otherwise 7-9pm works")
        reply = await self.convert(message)

        self.assertEqual(self.http.post_initial_response.await_args.args[0]["data"]["flags"], ipy.MessageFlags.EPHEMERAL)
        expected = (f"`Friday 22:00 UTC` → {stamp(20, 22, 'F')} · {stamp(20, 22, 'R')}\n"
                    f"`7-9pm` → {stamp(17, 18, 't')} – {stamp(17, 20, 't')}\n\n"
                    "*Times without a time zone use the author’s saved time zone.*")
        self.assertEqual(reply["content"], expected)
        self.assertEqual(buttons(reply), ["Post"])
        self.channel.send.assert_not_awaited()

        await self.cog.post_conversion.callback.func(self.cog, self.press(reply, "Post"))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.args, (expected,))
        self.assertIs(self.channel.send.await_args.kwargs["reply_to"], message)
        self.assertEqual(self.channel.send.await_args.kwargs["allowed_mentions"].to_dict(), {"replied_user": False})
        receipt = self.http.edit_interaction_message.await_args.args[0]
        self.assertEqual((receipt["content"], receipt["components"]), (f"{SUCCESS_EMOJI} Times posted.", []))

    async def test_missing_author_zone_uses_the_viewers_zone_without_saving_it_for_the_author(self):
        await TimestampPreference(id=9, zone="America/New_York").insert()
        message = self.chat_message("monday at 21 utc? if not, 9pm")
        reply = await self.convert(message)
        written = f"`monday at 21 utc` → {stamp(16, 21, 'F')} · {stamp(16, 21, 'R')}"
        self.assertEqual(reply["content"], f"{written}\n`9pm` → needs a time zone\n\n"
                                           "*Choose a time zone for times written without one.*")
        self.assertEqual(buttons(reply), ["Use My Time Zone", "Choose Time Zone"])

        await self.cog.use_conversion_zone.callback.func(self.cog, self.press(reply, "Use My Time Zone"))
        converted = self.http.edit_interaction_message.await_args.args[0]
        expected = f"{written}\n`9pm` → {stamp(17, 2, 't')}\n\n*Times without a time zone use `America/New_York`.*"
        self.assertEqual(converted["content"], expected)
        self.assertEqual(buttons(converted), ["Post"])

        await self.cog.post_conversion.callback.func(self.cog, self.press(converted, "Post", user=10))
        refusal = self.http.post_initial_response.await_args.args[0]["data"]
        self.assertEqual(refusal["content"], f"{ERROR_EMOJI} You cannot interact with another user's components.")
        self.channel.send.assert_not_awaited()

        await self.cog.post_conversion.callback.func(self.cog, self.press(converted, "Post"))
        self.assertEqual(self.channel.send.await_args.args, (expected,))

        await self.cog.pick_conversion_zone.callback.func(self.cog, self.press(reply, "Choose Time Zone"))
        modal_id = self.http.post_initial_response.await_args.args[0]["data"]["custom_id"]
        ctx = self.context(ipy.ModalContext, {"custom_id": modal_id, "components": [
            {"type": 1, "components": [{"type": 4, "custom_id": "zone", "value": "London"}]},
        ]})
        await self.cog.enter_conversion_zone.callback.func(self.cog, ctx, **ctx.responses)
        self.assertIn(f"`9pm` → {stamp(16, 21, 't')}", self.http.edit_interaction_message.await_args.args[0]["content"])
        self.assertIsNone(await TimestampPreference.get(21))
        self.assertEqual((await TimestampPreference.get(9)).zone, "America/New_York")

    async def test_author_choosing_a_zone_saves_it_and_an_unknown_zone_changes_nothing(self):
        message = self.chat_message("tomorrow at 19:00", author=9)
        reply = await self.convert(message)
        self.assertEqual(reply["content"], "`tomorrow at 19:00` → needs a time zone\n\n"
                                           "*Choose a time zone for times written without one.*")
        self.assertEqual(buttons(reply), ["Choose Time Zone"])

        await self.cog.pick_conversion_zone.callback.func(self.cog, self.press(reply, "Choose Time Zone"))
        modal = self.http.post_initial_response.await_args.args[0]
        self.assertEqual(modal["type"], 9)
        for zone in ("nowhere", "EST"):
            ctx = self.context(ipy.ModalContext, {"custom_id": modal["data"]["custom_id"], "components": [
                {"type": 1, "components": [{"type": 4, "custom_id": "zone", "value": zone}]},
            ]})
            await self.cog.enter_conversion_zone.callback.func(self.cog, ctx, **ctx.responses)
            if zone == "nowhere":
                error = self.http.post_initial_response.await_args.args[0]["data"]
                self.assertTrue(error["content"].startswith(str(ERROR_EMOJI)))
                self.assertIsNone(await TimestampPreference.get(9))

        # `EST` is saved as New York time, which keeps daylight saving, not as a fixed UTC-05:00.
        self.assertEqual((await TimestampPreference.get(9)).zone, "America/New_York")
        converted = self.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(converted["content"], f"`tomorrow at 19:00` → {stamp(18, 0, 'F')} · {stamp(18, 0, 'R')}\n\n"
                                               "*Times without a time zone use `America/New_York`.*")
        self.assertEqual(buttons(converted), ["Post"])

    async def test_no_times_deleted_message_and_refused_posts_leave_a_private_error_and_no_reply(self):
        reply = await self.convert(self.chat_message("we need 25 attacks at 3 stars each"))
        self.assertTrue(reply["content"].startswith(f"{ERROR_EMOJI} I couldn’t find a time in this message."))
        self.assertEqual(reply["components"], [])
        reply = await self.convert(self.chat_message("9pm USA time?"))
        self.assertEqual((reply["content"], reply["components"]), ("`9pm USA time` → time zone unclear", []))

        await TimestampPreference(id=21, zone="Europe/Berlin").insert()
        message = self.chat_message("at 9pm?")
        forbidden = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        none = ipy.Permissions.NONE
        for case, member, bot, expected in (
            ("deleted", MESSAGE_PERMISSIONS, MESSAGE_PERMISSIONS, "The message is no longer available."),
            ("member cannot send", none, MESSAGE_PERMISSIONS, "You don’t have permission to send messages here."),
            ("bot cannot send", MESSAGE_PERMISSIONS, none, "I don’t have permission to send messages here."),
            ("Discord refused", MESSAGE_PERMISSIONS, MESSAGE_PERMISSIONS, "I can’t post the times here. Check my permissions."),
            ("locked thread", MESSAGE_PERMISSIONS, MESSAGE_PERMISSIONS, "This thread is locked."),
        ):
            with self.subTest(case=case):
                self.member_permissions, self.app_permissions = member, bot
                if case == "locked thread":
                    self.use_private_thread()
                    self.channel.locked = True
                self.channel.send.reset_mock(side_effect=True)
                self.channel.send.side_effect = forbidden if case == "Discord refused" else None
                reply = await self.convert(message)
                self.channel.fetch_message.return_value = None if case == "deleted" else message
                await self.cog.post_conversion.callback.func(self.cog, self.press(reply, "Post"))
                receipt = self.http.edit_interaction_message.await_args.args[0]
                self.assertEqual((receipt["content"], receipt["components"]), (f"{ERROR_EMOJI} {expected}", []))
                if case != "Discord refused":
                    self.channel.send.assert_not_awaited()

    async def test_post_publishes_only_the_preview_shown_and_only_once(self):
        await TimestampPreference(id=21, zone="Europe/Berlin").insert()
        message = self.chat_message("at 21:00? 9pm USA time also works")
        reply = await self.convert(message)
        self.assertEqual(reply["content"], f"`at 21:00` → {stamp(17, 20, 't')}\n`9pm USA time` → time zone unclear\n\n"
                                           "*Times without a time zone use the author’s saved time zone.*")

        await TimestampPreference.get_pymongo_collection().update_one({"_id": 21}, {"$set": {"zone": "America/New_York"}})
        await self.cog.post_conversion.callback.func(self.cog, self.press(reply, "Post"))
        self.channel.send.assert_not_awaited()
        refreshed = self.http.edit_interaction_message.await_args.args[0]
        self.assertEqual(refreshed["content"].split("\n")[0], f"`at 21:00` → {stamp(17, 2, 't')}")
        self.assertEqual(buttons(refreshed), ["Post"])

        second_press = self.press(refreshed, "Post")

        async def press_again_while_posting(*_args, **_kwargs):
            await self.cog.post_conversion.callback.func(self.cog, second_press)

        self.channel.send.side_effect = press_again_while_posting
        with fail_after(5):
            await self.cog.post_conversion.callback.func(self.cog, self.press(refreshed, "Post"))
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.args, (refreshed["content"],))
        refusal = self.http.post_initial_response.await_args_list[-1].args[0]["data"]
        self.assertEqual(refusal["content"], f"{ERROR_EMOJI} These times are already being posted.")
        receipt = self.http.edit_interaction_message.await_args.args[0]
        self.assertEqual((receipt["content"], receipt["components"]), (f"{SUCCESS_EMOJI} Times posted.", []))
