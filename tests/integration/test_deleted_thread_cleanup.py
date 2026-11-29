from unittest.mock import AsyncMock, MagicMock, call, patch

from pymongo.errors import AutoReconnect

from elo_bot.db import Clan, Match
from elo_bot.db.sequential_models import HelperSequentialRun
from elo_bot.db.thread_cleanup_models import DeletedThreadCleanup
from elo_bot.features.finals.lifecycle import confirm_bracket
from elo_bot.features.matches import resources, thread_cleanup
from tests.integration._final_fixture import FinalScenarioCase
from tests.test_final_sequential_hosting import run_document


class TestDeletedThreadCleanup(FinalScenarioCase):
    async def test_restarts_after_match_deletion_and_does_not_free_a_new_clan_owner(self):
        final = await confirm_bracket(await self.roster(8), "manager")
        source = await self.scheduled_pairing(final, "QF1")
        tag = "#RECOVERY"
        thread_id = "123456789"
        await Match.get_pymongo_collection().update_one(
            {"_id": source.id}, {"$set": {"thread": thread_id, "host_clans": [tag, None]}},
        )
        clan = await Clan(name="Recovery clan", tag=tag, availability_str=f"<#{thread_id}>").insert()
        remove_task = AsyncMock(side_effect=[AutoReconnect("lost cleanup"), None, None])
        close = AsyncMock(side_effect=[False, True, True])
        with (
            patch.object(thread_cleanup, "close_runs_for_thread", close),
            patch.object(thread_cleanup, "remove_helper_task", remove_task),
        ):
            await thread_cleanup.reconcile_deleted_thread(MagicMock(), thread_id)
            self.assertIsNone(await Match.get(source.id))
            self.assertIsNotNone(await DeletedThreadCleanup.get(source.id))
            self.assertEqual((await Clan.get(clan.id)).availability_str, f"<#{thread_id}>")
            remove_task.assert_not_awaited()

            # Another owner has the clan by the time the old cleanup is retried.
            await Clan.get_pymongo_collection().update_one(
                {"_id": clan.id}, {"$set": {"availability_str": "<#987654321>"}},
            )
            with self.assertLogs(level="ERROR"):
                await thread_cleanup.resume_deleted_thread_effects()
            self.assertIsNotNone(await DeletedThreadCleanup.get(source.id))
            await thread_cleanup.resume_deleted_thread_effects()

        self.assertIsNone(await DeletedThreadCleanup.get(source.id))
        self.assertEqual((await Clan.get(clan.id)).availability_str, "<#987654321>")
        first, second = (participant.user_id for participant in source.participants)
        self.assertEqual(remove_task.await_args_list, [
            call(thread_id, first), call(thread_id, first), call(thread_id, second),
        ])

    async def test_final_cleanup_cannot_release_a_clan_with_an_unconfirmed_helper_job(self):
        final = await confirm_bracket(await self.roster(8), "manager")
        source = await self.scheduled_pairing(final, "QF1")
        source.thread, source.host_clans = "123456789", ["#PROTECTED", None]
        clan = await Clan(name="Protected clan", tag="#PROTECTED", availability_str="<#123456789>").insert()
        ledger = HelperSequentialRun.get_pymongo_collection()
        row = run_document(match_id=source.id, thread_id=source.thread, host_clan_tag=clan.tag,
                           state="UNCERTAIN", job_id=None)
        await ledger.insert_one(row)

        await resources.free_match_clans(source)
        self.assertEqual((await Clan.get(clan.id)).availability_str, "<#123456789>")
        await ledger.update_one({"_id": row["_id"]}, {"$set": {"state": "TERMINAL", "open": False}})
        await resources.free_match_clans(source)
        self.assertEqual((await Clan.get(clan.id)).availability_str, "Available")
