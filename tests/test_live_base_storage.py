import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import coc
import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.features.base_store import live_service
from elo_bot.features.base_store import live_publication
from elo_bot.features.base_store import clan_lookup
from elo_bot.features.base_store import schedule_clan
from elo_bot.features.base_store import storage
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.game import HOST_CLAN_CHOICES
from elo_bot.config.presentation import CLAN_LINK_PREFIX
from elo_bot.features.base_store.live import live_pair_ready, ready_live_reservation_id
from tests._live_base_fixture import CLAN, LiveBaseFixture
from tests._stored_start_fixture import terminal_job


class TestLiveBaseStorage(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.f = LiveBaseFixture()
        await self.f.setup(self)

    async def store(self):
        await live_service.store_self_live_bases(self.f.runtime, self.f.ctx, await self.f.find({"token": "LIVE"}))

    async def test_stores_opponents_bases_in_two_slots_then_publishes_both_players(self):
        self.f.jobs(["succeeded", "succeeded"])
        await self.store()
        self.assertEqual(self.f.http.create_payloads, [{
            "type": "store_bases", "requested_by": "111", "payload": {
                "host_clan_tag": CLAN, "slot": index + 1,
                "base_links": [f"https://base.example/{user}/{i}" for i in range(3)],
            },
        } for index, user in enumerate((222, 111))])
        first_write = self.f.writes[0][1]["$set"]
        self.assertIn("participants.0.base_store", first_write)
        self.assertIn("participants.1.base_store", first_write)
        self.assertFalse(first_write["participants.0.base_store"]["ready"])
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertEqual(stores[0]["reservation_id"], stores[1]["reservation_id"])
        self.assertEqual(stores[0]["message_id"], stores[1]["message_id"])
        message = self.f.messages[stores[0]["message_id"]]
        self.assertEqual(message.content, "<@111> <@222>")
        self.assertEqual(message.embeds[0].title, "**Bases Stored**")
        self.assertFalse(self.f.channel.send.await_args.kwargs["embed"].description)
        self.assertFalse(message.embeds[0].description)
        self.assertEqual(message.embeds[0].fields[0].value,
                         "**[Player 111](<https://discordapp.com/users/111?tab=wishlist>)**\n"
                         "**[Player 222](<https://discordapp.com/users/222?tab=wishlist>)**")
        self.assertEqual(message.embeds[0].fields[3].value,
                         "**[Player 111](<https://discordapp.com/users/111?tab=wishlist>)** — Slot 1\n"
                         "**[Player 222](<https://discordapp.com/users/222?tab=wishlist>)** — Slot 2")
        self.assertEqual([b.label for b in message.components[0].components], ["Start Match", "Undo"])
        self.assertTrue(message.components[0].components[0].custom_id.startswith("helper_stored_live_start|"))
        self.assertTrue(live_pair_ready(await self.f.find({}), stores[0]["reservation_id"]))
        self.assertEqual(ready_live_reservation_id(await self.f.find({})), stores[0]["reservation_id"])
        self.assertEqual((await self.f.slots())[CLAN], [])

    async def test_second_job_failure_retains_both_reservations_without_start(self):
        self.f.jobs(["succeeded", "failed"])
        await self.store()
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertEqual([s["ready"] for s in stores], [True, False])
        self.assertEqual((await self.f.slots())[CLAN], [])
        message = self.f.messages[stores[0]["message_id"]]
        self.assertEqual(message.embeds[0].title, "**Base Storage Incomplete**")
        self.assertFalse(message.embeds[0].description)
        self.assertEqual(message.embeds[0].fields[3].value,
                         "**[Player 111](<https://discordapp.com/users/111?tab=wishlist>)** — Slot 1\n"
                         "**[Player 222](<https://discordapp.com/users/222?tab=wishlist>)** — Slot 2")
        self.assertEqual([b.label for b in message.components[0].components], ["Undo"])

    async def test_coc_outage_after_storage_publishes_bound_live_controls(self):
        self.f.jobs(["succeeded", "succeeded"])
        self.f.runtime.coc_client.get_clan.side_effect = coc.Maintenance(503)
        with (
            patch.object(clan_lookup.Clan, "find_one", new=AsyncMock(return_value=self.f.clan)) as lookup,
            self.assertLogs(level="ERROR"),
        ):
            await self.store()

        lookup.assert_awaited_once_with({"tag": CLAN})
        stores = [participant["base_store"] for participant in self.f.document["participants"]]
        self.assertEqual(len(self.f.http.create_payloads), 2)
        self.assertEqual(stores[0]["message_id"], stores[1]["message_id"])
        message = self.f.messages[stores[0]["message_id"]]
        clan_field = message.embeds[0].fields[2].value
        self.assertIn(self.f.clan.name, clan_field)
        self.assertIn(f"{CLAN_LINK_PREFIX}{CLAN[1:]}", clan_field)
        start, undo = message.components[0].components
        reservation = stores[0]["reservation_id"]
        self.assertEqual(start.custom_id.split("|")[0], "helper_stored_live_start")
        self.assertEqual(undo.custom_id.split("|")[0], "helper_stored_live_undo")
        self.assertEqual({start.custom_id.split("|")[2], undo.custom_id.split("|")[2]}, {reservation})
        self.assertTrue(live_pair_ready(await self.f.find({}), stores[0]["reservation_id"]))

    async def test_first_job_cancel_prevents_second_job_but_retains_pair(self):
        self.f.jobs(["cancelled"])
        await self.store()
        self.assertEqual(len(self.f.http.create_payloads), 1)
        self.assertTrue(all(p["base_store"] for p in self.f.document["participants"]))

    async def test_failed_claim_prevents_helper_jobs(self):
        self.f.write.side_effect = PyMongoError("offline")
        await self.store()
        self.assertFalse(self.f.http.create_payloads)
        self.assertTrue(all(p["base_store"] is None for p in self.f.document["participants"]))

    async def test_publication_failure_keeps_successful_reservations_and_retry_recovers(self):
        self.f.jobs(["succeeded", "succeeded"])
        self.f.channel.send.side_effect = ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
        await self.store()
        self.assertTrue(all(p["base_store"]["ready"] for p in self.f.document["participants"]))
        self.f.channel.send.side_effect = self.f.send_public
        await self.store()
        self.assertEqual(len(self.f.http.create_payloads), 2)
        self.assertEqual(len(self.f.channel.send.await_args_list), 2)
        self.assertIn("Live stored-base controls were restored", self.f.ctx.send.await_args.args[0])

    async def test_no_clan_with_both_slots_prevents_storage(self):
        self.f.runtime._base_store_sync_slots = AsyncMock(return_value={CLAN: ["Slot 2"]})
        await self.store()
        self.assertFalse(self.f.http.create_payloads)
        self.assertFalse(self.f.writes)

    async def test_stale_pair_during_publication_cannot_enable_start(self):
        message = self.f.add_pair()
        source = await self.f.find({})
        original = message.edit.side_effect
        async def edit(**kwargs):
            result = await original(**kwargs)
            if kwargs.get("components"):
                self.f.document["participants"][1]["base_store"] = None
            return result
        message.edit.side_effect = edit
        self.assertFalse(await live_publication.publish_live_storage(self.f.runtime, self.f.ctx, source))
        self.assertEqual(message.components, [])
        self.assertEqual(message.embeds[0].title, "**Base Storage Unavailable**")
        self.assertFalse(message.embeds[0].description)


    async def test_recovery_during_active_storage_does_not_change_message_binding(self):
        self.f.add_pair()
        lease = await self.f.runtime._base_store_try_reserve_side("LIVE", 1)
        try:
            await self.store()
        finally:
            lease.release()
        self.assertFalse(self.f.http.create_payloads)
        self.assertFalse(self.f.writes)
        self.assertIn("already in progress", self.f.ctx.send.await_args.args[0])

    async def test_ready_live_reservation_id_requires_the_named_pair(self):
        match = await self.f.find({})
        self.assertIsNone(ready_live_reservation_id(match))
        self.f.add_pair()
        match = await self.f.find({})
        pair = match.participants[0].base_store.reservation_id
        self.assertEqual(ready_live_reservation_id(match), pair)
        self.assertEqual(ready_live_reservation_id(match, pair), pair)
        self.assertIsNone(ready_live_reservation_id(match, "a" * 16))
        match.participants[1].base_store.ready = False
        self.assertIsNone(ready_live_reservation_id(match, pair))

    async def test_scheduled_live_match_stores_both_players_and_schedule_shows_the_clan(self):
        # Given: a live match scheduled for later whose schedule names another host clan.
        scheduled_at = 2_000_000_000
        schedule = self.f.message()
        schedule.embeds = [ipy.Embed(title="**Match Scheduled**", fields=[
            ipy.EmbedField(name="**Host Clan**", value="[Old Clan](https://old.example)"),
        ])]
        self.f.document.update(is_war=False, times=[scheduled_at, scheduled_at],
                               scheduled_times=[scheduled_at, scheduled_at],
                               scheduled_host_clans=["#OLD", None], old_msgs=[schedule.id, None])
        self.f.jobs(["succeeded", "succeeded"])

        # When: both players' bases are stored.
        with patch.object(schedule_clan, "publish_match_message", new_callable=AsyncMock) as publish:
            await self.store()

        # Then: the pair is ready to start, and Start Match will use the clan holding it.
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertTrue(all(store["ready"] for store in stores))
        message = self.f.messages[stores[0]["message_id"]]
        self.assertEqual(message.embeds[0].title, "**Bases Stored**")
        self.assertEqual([b.label for b in message.components[0].components], ["Start Match", "Undo"])
        self.assertEqual(self.f.document["scheduled_host_clans"], [CLAN, CLAN])
        refreshed = publish.await_args.kwargs
        self.assertIs(refreshed["existing_message"], schedule)
        self.assertEqual(refreshed["embed"].fields[0].value, "[Stored Clan](https://clan.example)")
        select = refreshed["components"][0].components[0]
        self.assertEqual([option.value for option in select.options if option.default], [CLAN])

    async def test_requested_clan_without_two_free_slots_is_refused(self):
        # Given: a requested clan with no free base slots.
        other = str(HOST_CLAN_CHOICES[1].value)

        # When: both players' bases are stored there.
        await live_service.store_self_live_bases(
            self.f.runtime, self.f.ctx, await self.f.find({"token": "LIVE"}), clan_tag=other,
        )

        # Then: nothing is reserved or sent to Helper, and the loading message shows why.
        loading = self.f.ctx.send.await_args
        self.assertIn("Storing both players' bases", loading.args[0])
        self.assertEqual(self.f.ctx.edit.await_args.kwargs["content"],
                         f"{ERROR_EMOJI} **{HOST_CLAN_CHOICES[1].name}** does not have both base slots free.")
        self.assertFalse(self.f.writes)
        self.assertFalse(self.f.http.create_payloads)

    async def test_manual_pair_reserves_both_slots_without_helper(self):
        # When: a helper reserves both players' slots to store the bases by hand.
        await live_service.reserve_live_bases_manually(
            self.f.runtime, self.f.ctx, await self.f.find({"token": "LIVE"}), clan_tag=None, helper_id="333",
        )

        # Then: both slots are reserved and ready in one clan, and no Helper job ran.
        self.assertFalse(self.f.http.create_payloads)
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertEqual([(s["clan_tag"], s["slot"], s["ready"]) for s in stores],
                         [(CLAN, "Slot 1", True), (CLAN, "Slot 2", True)])
        message = self.f.messages[stores[0]["message_id"]]
        self.assertEqual(message.embeds[0].title, "**Base Slots Reserved**")
        self.assertIn("333", message.embeds[0].fields[1].value)
        instructions = self.f.ctx.send.await_args.args[0]
        self.assertTrue(instructions.startswith("Please store the bases in **Stored Clan**."))
        self.assertIn("**Slot 1 · <@222>'s Bases** (attacked by <@111>)", instructions)
        self.assertIn("**Slot 2 · <@111>'s Bases** (attacked by <@222>)", instructions)
        self.assertIn("https://base.example/222/0", instructions)

    async def test_raid_pair_shows_pending_storage_then_stores_without_prompts(self):
        # Given: Helper stores each slot successfully without an interaction to report progress.
        helper = self.enterContext(patch.object(live_service, "store_bases", new=AsyncMock(
            return_value=terminal_job("store_bases", "succeeded"),
        )))
        interactive = self.enterContext(patch.object(live_service, "store_bases_interactively", new_callable=AsyncMock))

        # When: raid auto-store stores both players.
        await live_service.store_self_live_bases(
            self.f.runtime, self.f.ctx, await self.f.find({"token": "LIVE"}), raid_autostore=True,
        )

        # Then: the pending message is bound first, Helper stores both slots, and the same message shows the result.
        pending = self.f.channel.send.await_args_list[0].kwargs["embed"]
        self.assertIn("before raid weekend", pending.description)
        self.assertEqual([call.args[2].slot for call in helper.await_args_list], [1, 2])
        interactive.assert_not_awaited()
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertTrue(all(store["ready"] for store in stores))
        self.assertEqual(stores[0]["message_id"], stores[1]["message_id"])
        self.assertEqual(self.f.messages[stores[0]["message_id"]].embeds[0].title, "**Bases Stored**")

    async def test_scout_images_added_while_helper_stores_do_not_make_storage_incomplete(self):
        # Given: a Final adds scout images to the chosen bases while Helper stores them.
        async def store(_runtime, _ctx, payload):
            for participant in self.f.document["participants"]:
                for base in participant["bases"]:
                    base.update(image="scout-image", scout_view=True)
            return terminal_job("store_bases", "succeeded")

        self.enterContext(patch.object(live_service, "store_bases_interactively", new=AsyncMock(side_effect=store)))

        # When: both players' bases are stored.
        await self.store()

        # Then: both slots are ready and the loading message reports success.
        stores = [p["base_store"] for p in self.f.document["participants"]]
        self.assertTrue(all(store["ready"] for store in stores))
        self.assertEqual(self.f.messages[stores[0]["message_id"]].embeds[0].title, "**Bases Stored**")
        self.assertEqual(self.f.ctx.edit.await_args_list[-1].kwargs["content"],
                         f"{SUCCESS_EMOJI} Both players' bases were stored successfully.")

    async def test_refused_first_job_releases_both_slots_and_says_why(self):
        # Given: Helper refuses the first store job, so nothing is stored in game.
        self.enterContext(patch.object(storage, "sync_base_store_slots", new=AsyncMock(side_effect=self.f.slots)))
        self.f.http.create_status = 409
        self.f.http.create_body = {"error": "Helper bot is currently busy hosting a tournament match."}

        # When: both players' bases are stored.
        await self.store()

        # Then: both slots are free again and the loading message gives Helper's reason.
        self.assertEqual(len(self.f.http.create_payloads), 1)
        self.assertTrue(all(p["base_store"] is None and not p["opponent_bases_stored"]
                            for p in self.f.document["participants"]))
        self.assertEqual(self.f.ctx.edit.await_args.kwargs["content"], (
            f"{ERROR_EMOJI} Helper refused the request: Helper bot is currently busy hosting a tournament match. "
            "No bases were stored, and both slots were released."
        ))
