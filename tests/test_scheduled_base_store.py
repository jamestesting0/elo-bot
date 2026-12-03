import unittest
from unittest.mock import AsyncMock, patch

from elo_bot.features.base_store import preparation, self_service, storage
from elo_bot.features.base_store.models import BaseStorePreparationRequest, PreparedBaseStore, SelfBaseStoreRequest
from elo_bot.integrations.helper_api import HelperJobCreateRejected
from tests._raid_autostore_fixture import RaidAutostoreFixture
from tests._stored_start_fixture import terminal_job

SCHEDULED_AT = 2_000_000_000


class TestScheduledBaseStore(RaidAutostoreFixture):
    async def autostore(self, player: int = 0) -> None:
        self.interactive.return_value = terminal_job("store_bases", "succeeded")
        snapshot = await self.find({"token": "RAID"})
        await self_service.store_self_bases(
            self.runtime, self.ctx, SelfBaseStoreRequest(snapshot, player, helper_id="999"),
        )

    def sent(self) -> str:
        return "\n".join(str(message.get("content")) for message in self.messages.values())

    async def test_scheduled_side_is_stored_and_its_host_clan_follows_the_bases(self) -> None:
        # Given: a war side scheduled for later, with a host already chosen on the schedule.
        self.persisted["times"][0] = self.persisted["scheduled_times"][0] = SCHEDULED_AT
        self.persisted["hosts"][0] = "555"
        self.persisted["scheduled_host_clans"][0] = "#ELSEWHERE"

        # When: a helper runs autostore for that side.
        await self.autostore()

        # Then: the scheduled side is stored, and Start Match will use the clan holding the bases.
        store = self.persisted["participants"][0]["base_store"]
        self.assertIsNotNone(store)
        self.assertTrue(store["ready"])
        self.assertEqual(self.persisted["scheduled_host_clans"][0], store["clan_tag"])
        self.assertIn("The bases were stored successfully.", self.sent())
        self.assertNotIn("already started", self.sent())

    async def test_started_side_is_still_refused(self) -> None:
        # Given: the side has started (a start time without a schedule).
        self.persisted["times"][0] = SCHEDULED_AT
        self.persisted["hosts"][0] = "555"

        # When: a helper runs autostore for that side.
        await self.autostore()

        # Then: nothing is reserved and the helper is told why.
        self.assert_unreserved()
        self.interactive.assert_not_awaited()
        self.assertIn("The match has already started. No bases were stored.", self.sent())

    async def test_requested_clan_is_used_for_one_player(self) -> None:
        # Given: a requested clan whose Slot 1 is taken.
        clan = list(self.slots)[1]
        self.slots[clan].remove("Slot 1")
        self.interactive.return_value = terminal_job("store_bases", "succeeded")
        snapshot = await self.find({"token": "RAID"})

        # When: autostore is told to use that clan.
        await self_service.store_self_bases(
            self.runtime, self.ctx, SelfBaseStoreRequest(snapshot, 0, helper_id="999", clan_tag=clan),
        )

        # Then: the free slot in that clan is reserved.
        store = self.persisted["participants"][0]["base_store"]
        self.assertEqual((store["clan_tag"], store["slot"]), (clan, "Slot 2"))

    async def test_refused_store_releases_the_slot_and_shows_helpers_reason(self) -> None:
        # Given: Helper refuses the job, so nothing is stored in game.
        self.enterContext(patch.object(storage, "sync_base_store_slots", new=AsyncMock(return_value={})))
        self.interactive.return_value = HelperJobCreateRejected(error="Helper bot is currently busy")
        snapshot = await self.find({"token": "RAID"})

        # When: a helper runs autostore.
        await self_service.store_self_bases(
            self.runtime, self.ctx, SelfBaseStoreRequest(snapshot, 0, helper_id="999"),
        )

        # Then: the slot is free again and the reply carries Helper's reason.
        self.assert_unreserved()
        self.assertIn("Helper refused the request: Helper bot is currently busy. "
                      "No bases were stored, and the slot was released.", self.sent())

    async def test_requested_slot_without_a_clan_is_kept(self) -> None:
        # Given: the first clan has both slots free.
        first = list(self.slots)[0]

        # When: a helper asks for Slot 2 without choosing a clan.
        prepared = await preparation.prepare_base_store(
            self.runtime, BaseStorePreparationRequest(thread_id="100", player=0, clan=None, slot="Slot 2"),
        )

        # Then: Slot 2 is reserved rather than the first free slot.
        self.assertIsInstance(prepared, PreparedBaseStore)
        self.assertEqual((prepared.clan_tag, prepared.slot), (first, "Slot 2"))


if __name__ == "__main__":
    unittest.main()
