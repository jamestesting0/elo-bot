"""`/match base remove` against real MongoDB: stored or started bases are never removed, even when the
reservation or start commits between the command's read and its write."""
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db import BaseLink, Match, OverrideCode, Participant
from elo_bot.extensions.match import MatchCommands
from tests.integration._final_fixture import FinalMongoCase

LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
STORE = {"clan_tag": "#CLAN", "slot": "Slot 1", "reservation_id": "R1", "ready": True}


class TestMatchBaseRemoveGuard(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        match = Match(token="TOKEN", matched_time=1, thread="123", is_war=True,
                      final_districts=["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"],
                      participants=[Participant(user_id="111", bases=[BaseLink(link=LINK, image="i"), None, None]),
                                    Participant(user_id="222")])
        await match.insert()
        # Legacy rows predate message publications and the stored-base flag.
        await Match.get_pymongo_collection().update_one(
            {"_id": match.id},
            {"$unset": {"message_publications": "", "participants.1.opponent_bases_stored": ""}})
        self.match_id = match.id
        bot = MagicMock()
        bot.owner.id = 999
        self.cog = MatchCommands(bot)

    async def remove(self, concurrent=None) -> str:
        async def override_check(*_args):
            if concurrent is not None:
                await Match.get_pymongo_collection().update_one({"_id": self.match_id}, concurrent)
            return False

        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        ctx.author.id = 111
        ctx.channel.id = 123
        with patch.object(OverrideCode, "is_valid", new=AsyncMock(side_effect=override_check)):
            await self.cog.match_base_remove.callback.func(self.cog, ctx)
        return ctx.send.await_args.args[0]

    async def stored_bases(self) -> list:
        return (await Match.get(self.match_id)).participants[0].bases

    async def test_unstored_bases_are_removed(self):
        self.assertEqual(await self.remove(), f"{SUCCESS_EMOJI} You have successfully removed all bases "
                                              "submitted by <@111>!")
        self.assertEqual(await self.stored_bases(), [None, None, None])

    async def test_stored_bases_are_refused(self):
        await Match.get_pymongo_collection().update_one({"_id": self.match_id},
                                                        {"$set": {"participants.1.base_store": STORE}})
        self.assertIn("Undo", await self.remove())
        self.assertEqual((await self.stored_bases())[0].link, LINK)

    async def test_a_reservation_committed_mid_command_wins(self):
        reply = await self.remove({"$set": {"participants.1.base_store": STORE}})
        self.assertEqual(reply, f"{ERROR_EMOJI} The match changed, so no base was removed. "
                                "Check the match and try again.")
        self.assertEqual((await self.stored_bases())[0].link, LINK)

    async def test_a_start_committed_mid_command_wins(self):
        reply = await self.remove({"$set": {"times.1": 100, "hosts.1": "555"}})
        self.assertTrue(reply.startswith(str(ERROR_EMOJI)))
        self.assertEqual((await self.stored_bases())[0].link, LINK)
