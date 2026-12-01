from unittest.mock import MagicMock

import interactions as ipy

from elo_bot.core.finals import FinalError
from elo_bot.features.finals.lifecycle import confirm_bracket, final_for_view
from elo_bot.features.finals.publication import publish_bracket, repost_bracket
from tests.integration._final_ui_fixture import FinalUICase


class TestFinalBracketRepost(FinalUICase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.final = await confirm_bracket(self.final, "9")
        await publish_bracket(self.bot, self.final)
        self.final = await final_for_view()
        self.first = self.posts[self.final.bracket_message_id]

    async def test_a_round_reposts_the_bracket_once_and_deletes_the_old_post(self):
        self.assertEqual(await repost_bracket(self.bot, self.final, "Semifinals"), (True, None))
        current = await final_for_view()
        self.assertNotEqual(current.bracket_message_id, self.final.bracket_message_id)
        self.assertEqual(current.bracket_reposted_round, "Semifinals")
        self.first.delete.assert_awaited_once()
        self.posts[current.bracket_message_id].pin.assert_awaited_once()

        # Starting the same round again (e.g. after a partial start) does not post a third bracket.
        sent = self.channel.send.await_count
        self.assertEqual(await repost_bracket(self.bot, current, "Semifinals"), (False, None))
        self.assertEqual(self.channel.send.await_count, sent)

    async def test_a_failed_repost_keeps_the_old_post_as_the_bracket(self):
        self.channel.send.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))

        with self.assertRaises(FinalError):
            await repost_bracket(self.bot, self.final, "Semifinals")

        current = await final_for_view()
        self.assertEqual(current.bracket_message_id, self.final.bracket_message_id)
        self.assertIsNone(current.bracket_reposted_round)
        self.first.delete.assert_not_awaited()

    async def test_a_failure_after_the_new_post_still_replaces_the_old_one_once(self):
        # Pinning the new post fails after it was sent: it is the bracket now, so the old post must still go.
        original_send = self.channel.send.side_effect

        async def send(**payload):
            message = await original_send(**payload)
            message.pin.side_effect = ipy.errors.HTTPException(MagicMock(status=503, reason="Unavailable"))
            return message

        self.channel.send.side_effect = send
        with self.assertRaises(FinalError):
            await repost_bracket(self.bot, self.final, "Semifinals")

        current = await final_for_view()
        self.assertNotEqual(current.bracket_message_id, self.final.bracket_message_id)
        self.assertEqual(current.bracket_reposted_round, "Semifinals")
        self.first.delete.assert_awaited_once()
        sent = self.channel.send.await_count
        self.assertEqual(await repost_bracket(self.bot, current, "Semifinals"), (False, None))
        self.assertEqual(self.channel.send.await_count, sent)

    async def test_a_note_says_when_only_the_old_post_could_not_be_deleted(self):
        self.first.delete.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))

        with self.assertLogs(level="ERROR"):
            reposted, note = await repost_bracket(self.bot, self.final, "Semifinals")

        self.assertTrue(reposted)
        self.assertEqual(note, "The bracket was posted again, but the previous bracket post could not be deleted.")
        self.assertEqual((await final_for_view()).bracket_reposted_round, "Semifinals")
