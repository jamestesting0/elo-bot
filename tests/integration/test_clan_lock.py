from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.db import Clan, Match
from elo_bot.features.base_store.repository import sync_base_store_slots
from elo_bot.extensions.embed import EmbedCommands
from elo_bot.features.matches import resources
from tests.integration._final_fixture import FinalScenarioCase


class TestClanAvailabilitySelect(FinalScenarioCase):
    async def select(self, tag: str) -> str:
        cog = EmbedCommands(MagicMock())
        ctx = MagicMock(spec=ipy.ComponentContext, values=[tag], send=AsyncMock())
        ctx.author.has_role.return_value = True
        await cog.free_clan_select.callback.func(cog, ctx)
        return ctx.send.await_args.args[0]

    async def availability(self, tag: str) -> str:
        return (await Clan.find_one(Clan.tag == tag)).availability_str

    async def test_selecting_a_clan_locks_it_and_selecting_it_again_frees_it(self):
        await Clan(name="Alpha", tag="#ALPHA", availability_str="Available").insert()

        self.assertEqual(await self.select("#ALPHA"),
                         f"{SUCCESS_EMOJI} **Alpha** is locked. Select it again to free it.")
        self.assertEqual(await self.availability("#ALPHA"), "Locked")
        # Every hosting path claims only an Available clan.
        self.assertFalse(await resources.is_clan_available("#ALPHA"))

        self.assertEqual(await self.select("#ALPHA"), f"{SUCCESS_EMOJI} **Alpha** is available.")
        self.assertEqual(await self.availability("#ALPHA"), "Available")
        self.assertFalse(resources.is_resource_clan_locked("#ALPHA"))

    async def test_selecting_an_occupied_clan_frees_it(self):
        await Clan(name="Bravo", tag="#BRAVO", availability_str="<#777> <@1> vs <@2> <t:1:R>").insert()

        self.assertEqual(await self.select("#BRAVO"), f"{SUCCESS_EMOJI} **Bravo** is available.")
        self.assertEqual(await self.availability("#BRAVO"), "Available")

    async def test_a_clan_taken_by_a_match_meanwhile_is_not_locked(self):
        # The select read the clan as Available, then a match claimed it before the lock was written.
        clan = await Clan(name="Charlie", tag="#CHARLIE", availability_str="<#777> <@1> vs <@2> <t:1:R>").insert()
        stale = clan.model_copy(update={"availability_str": "Available"})

        with patch("elo_bot.extensions.embed.Clan.find_one", new=AsyncMock(return_value=stale)):
            reply = await self.select("#CHARLIE")

        self.assertTrue(reply.startswith(f"{ERROR_EMOJI} The clan availability changed. Select the clan again."))
        self.assertEqual(await self.availability("#CHARLIE"), "<#777> <@1> vs <@2> <t:1:R>")
        self.assertFalse(resources.is_resource_clan_locked("#CHARLIE"))

    async def test_no_bases_are_stored_in_a_locked_clan(self):
        await Clan(name="Delta", tag="#DELTA", availability_str="Available").insert()
        self.assertEqual((await sync_base_store_slots("#DELTA"))["#DELTA"], ["Slot 1", "Slot 2"])
        await self.select("#DELTA")
        # A store would leave bases in a clan no match can start in.
        self.assertEqual((await sync_base_store_slots("#DELTA"))["#DELTA"], [])

    async def test_a_clan_held_by_a_helper_replay_is_not_freed(self):
        held = "<#777> <t:1:R> · Replay"
        await Clan(name="Echo", tag="#ECHO", availability_str=held).insert()

        self.assertEqual(await self.select("#ECHO"),
                         f"{ERROR_EMOJI} A Helper replay is using this clan. It is freed when the replay ends.")
        self.assertEqual(await self.availability("#ECHO"), held)

    async def test_a_finished_final_keeps_its_clan_locked_and_a_normal_match_frees_it(self):
        # A played Final's clan stays reserved for recording replays until a manager frees it.
        thread = "<#777> <@1> vs <@2> <t:1:R>"
        await Clan(name="Foxtrot", tag="#FOX", availability_str=thread).insert()
        await Clan(name="Golf", tag="#GOLF", availability_str=thread).insert()

        final = Match.model_construct(thread="777", is_war=False, host_clans=["#FOX", None],
                                      format="elo_final_seven")
        normal = Match.model_construct(thread="777", is_war=False, host_clans=["#GOLF", None])
        with patch("elo_bot.features.matches.resources.has_unresolved_thread_job", new=AsyncMock(return_value=False)):
            await resources.free_match_clans(final, locked=True)
        await resources.free_match_clans(normal)

        self.assertEqual(await self.availability("#FOX"), "Locked")
        self.assertEqual(await self.availability("#GOLF"), "Available")
        # Selecting it on the dashboard frees it as usual.
        self.assertEqual(await self.select("#FOX"), f"{SUCCESS_EMOJI} **Foxtrot** is available.")
