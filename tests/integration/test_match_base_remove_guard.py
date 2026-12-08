"""`/match base remove` against real MongoDB: stored or started bases are never removed, even when the
reservation or start commits between the command's read and its write, and a reservation read before a removal
committed is not made with the removed bases."""
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db import BaseLink, BaseStore, Match, OverrideCode, Participant
from elo_bot.extensions.match import MatchCommands
from elo_bot.features.base_store.preparation import _claim_base_store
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

    async def test_a_removal_committed_first_stops_a_reservation_read_before_it(self):
        # The reservation read the bases, then the removal committed: storing them would keep removed links.
        stale = await Match.get(self.match_id)
        self.assertTrue((await self.remove()).startswith(str(SUCCESS_EMOJI)))

        claimed = await _claim_base_store(stale, 1, BaseStore(**STORE))

        self.assertFalse(claimed)
        raw = await Match.get_pymongo_collection().find_one({"_id": self.match_id})
        self.assertIsNone(raw["participants"][1].get("base_store"))

    async def test_a_reservation_reads_unchanged_bases_and_holds_them(self):
        claimed = await _claim_base_store(await Match.get(self.match_id), 1, BaseStore(**STORE))
        self.assertTrue(claimed)
        self.assertIn("Undo", await self.remove())

    async def test_a_legacy_side_without_a_bases_list_has_nothing_to_remove(self):
        await Match.get_pymongo_collection().update_one({"_id": self.match_id},
                                                        {"$unset": {"participants.0.bases": ""}})
        self.assertEqual(await self.remove(), f"{ERROR_EMOJI} <@111> does not have any bases.")
        raw = await Match.get_pymongo_collection().find_one({"_id": self.match_id})
        self.assertNotIn("bases", raw["participants"][0])

    async def test_a_base_submitted_for_an_empty_district_during_remove_all_stays(self):
        # Regression: remove-all wrote None into every district, erasing a base submitted after its read.
        submitted = BaseLink(link=LINK.replace("AAAAA", "BBBBB"), image="j").model_dump()
        reply = await self.remove({"$set": {"participants.0.bases.1": submitted}})
        self.assertTrue(reply.startswith(str(SUCCESS_EMOJI)))
        bases = await self.stored_bases()
        self.assertIsNone(bases[0])
        self.assertEqual(bases[1].link, submitted["link"])
        self.assertIsNone(bases[2])

    async def test_a_base_replaced_during_the_removal_is_kept(self):
        replaced = BaseLink(link=LINK.replace("AAAAA", "CCCCC"), image="k").model_dump()
        reply = await self.remove({"$set": {"participants.0.bases.0": replaced}})
        self.assertEqual(reply, f"{ERROR_EMOJI} The match changed, so no base was removed. "
                                "Check the match and try again.")
        self.assertEqual((await self.stored_bases())[0].link, replaced["link"])

    async def test_a_legacy_war_row_without_is_war_is_removed_from(self):
        # Regression: the model loads a missing `is_war` as a war, but `{"is_war": True}` needs the field.
        await Match.get_pymongo_collection().update_one({"_id": self.match_id}, {"$unset": {"is_war": ""}})
        self.assertTrue((await self.remove()).startswith(str(SUCCESS_EMOJI)))
        raw = await Match.get_pymongo_collection().find_one({"_id": self.match_id})
        self.assertEqual(raw["participants"][0]["bases"], [None, None, None])
        self.assertNotIn("is_war", raw)
