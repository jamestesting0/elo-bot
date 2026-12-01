import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock, patch
import anyio
import interactions as ipy
from elo_bot.config.ids import FINAL_CHANNEL, STAFF_ROLE
from elo_bot.db import BaseStore, ServerState
from elo_bot.extensions.match import dashboards
from elo_bot.features.embeds.clan_availability import clan_availability_controls
from tests._patch_sites import patch_sites
from tests._match_commands_case import MatchCommandsCase


class TestMatchCommands(MatchCommandsCase):
    @patch_sites(('elo_bot.extensions.match.dashboards.HelperTask', 'elo_bot.features.matches.resources.HelperTask'))
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_update_hosting_queue_embed_shows_only_helper_tasks(
            self, mock_server_state_current, mock_helper_task):
        mock_server_state_current.return_value = MagicMock(
            hosting_queue_embed=MagicMock(channel=123, message=456)
        )
        embed = ipy.Embed(title="**Hosting Queue**", description="old")
        message = MagicMock(embeds=[embed])
        message.edit = AsyncMock()
        queue_channel = MagicMock()
        queue_channel.fetch_message = AsyncMock(return_value=message)
        queue_channel.guild.fetch_member = AsyncMock(return_value=MagicMock(id=111, display_name="Player"))
        self.bot.fetch_channel = AsyncMock(side_effect=[queue_channel, MagicMock()])

        task = MagicMock(thread=987, player_id="111", timestamp=3000)
        mock_helper_task.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[task])

        await self.cog.update_hosting_queue_embed.callback.func(self.cog)

        timestamp = ipy.Timestamp.fromtimestamp(3000).format(ipy.TimestampStyles.RelativeTime)
        message.edit.assert_awaited_once()
        self.assertEqual(message.edit.await_args.kwargs["embed"]["description"],
                         f"<#987> **[Player](<https://discordapp.com/users/111?tab=wishlist>)** {timestamp}\n")

    async def test_busy_queue_shows_complete_highest_priority_rows_and_discloses_overflow(self):
        message = MagicMock(embeds=[ipy.Embed(title="Hosting Queue")], edit=AsyncMock())
        queue = MagicMock(fetch_message=AsyncMock(return_value=message))
        queue.guild.fetch_member = AsyncMock(
            side_effect=lambda user: SimpleNamespace(id=user, display_name=f"Player with a normal name {user}"),
        )
        self.bot.fetch_channel.side_effect = lambda channel_id: queue if channel_id == 123 else MagicMock()
        state = SimpleNamespace(hosting_queue_embed=SimpleNamespace(channel=123, message=456))
        tasks = [
            SimpleNamespace(
                thread=str(987_123_456_789_012_300 + i // 2),
                player_id=str(111_123_456_789_012_300 + i), timestamp=1_800_000_000 + i,
            )
            for i in range(40)
        ]
        with (
            patch.object(ServerState, "current", new=AsyncMock(return_value=state)),
            patch.object(dashboards, "HelperTask") as stored_tasks,
        ):
            stored_tasks.find.return_value.sort.return_value.to_list = AsyncMock(return_value=tasks)
            await self.cog.update_hosting_queue_embed.callback.func(self.cog)

        description = message.edit.await_args.kwargs["embed"]["description"]
        displayed, notice = description.splitlines()[:-1], description.splitlines()[-1]
        self.assertLessEqual(len(description), ipy.EMBED_MAX_DESC_LENGTH)
        self.assertGreater(len(displayed), 0)
        self.assertLess(len(displayed), len(tasks))
        self.assertEqual(notice, f"*{len(tasks) - len(displayed)} more entries not shown.*")
        for line, task in zip(displayed, reversed(tasks)):
            self.assertTrue(line.startswith(f"<#{task.thread}>"))
            self.assertIn(f"/users/{task.player_id}?tab=wishlist>)**", line)
            self.assertTrue(line.endswith(f"<t:{task.timestamp}:R>"))

    async def test_final_war_queue_keeps_confirmed_time_after_staff_ping(self):
        # First side is scheduled; the other side only asked for help.
        match = SimpleNamespace(
            thread="987", routing_channel_id=FINAL_CHANNEL, format="elo_final_seven",
            is_war=True, final_superseded=False, final_result_id=None,
            participants=[SimpleNamespace(user_id="111"), SimpleNamespace(user_id="222")],
            times=[4000, None], scheduled_times=[4000, None], final_hosting_times=[None, None],
            final_legacy_hosting_evidence=[False, False], model_fields_set={"final_hosting_times"},
        )
        scheduled = MagicMock(thread="987", player_id="111", timestamp=4000, save_changes=AsyncMock())
        unscheduled = MagicMock(thread="987", player_id="222", timestamp=3500)
        thread = MagicMock(spec=ipy.ThreadChannel, id=987, parent_id=FINAL_CHANNEL)
        ping = ipy.events.MessageCreate(message=MagicMock(
            channel=thread, author=SimpleNamespace(id=111), content=f"<@&{STAFF_ROLE}>",
        ))
        message = MagicMock(embeds=[ipy.Embed(title="Hosting Queue")], edit=AsyncMock())
        queue = MagicMock(fetch_message=AsyncMock(return_value=message))
        queue.guild.fetch_member = AsyncMock(
            side_effect=lambda user: SimpleNamespace(id=user, display_name=f"Player {user}"),
        )
        self.bot.fetch_channel.side_effect = lambda channel_id: thread if str(channel_id) == "987" else queue
        state = SimpleNamespace(hosting_queue_embed=SimpleNamespace(channel=123, message=456))
        with (
            patch.object(ServerState, "current", new=AsyncMock(return_value=state)),
            patch("elo_bot.extensions.match.lifecycle.Match") as lifecycle_match,
            patch("elo_bot.extensions.match.dashboards.Match") as dashboard_match,
            patch("elo_bot.features.matches.resources.HelperTask") as stored_tasks,
            patch("elo_bot.features.matches.resources.datetime") as clock,
            patch("elo_bot.extensions.match.dashboards.HelperTask") as dashboard_tasks,
        ):
            lifecycle_match.find_one = dashboard_match.find_one = AsyncMock(return_value=match)
            stored_tasks.find_one = AsyncMock(return_value=scheduled)
            clock.now.return_value.timestamp.return_value = 3000
            dashboard_tasks.find.return_value.sort.return_value.to_list = AsyncMock(
                return_value=[unscheduled, scheduled],
            )

            await self.cog.on_message_create.callback(self.cog, ping)
            await self.cog.update_hosting_queue_embed.callback.func(self.cog)

        scheduled.save_changes.assert_awaited_once()
        self.assertEqual(scheduled.timestamp, 3000)
        self.assertEqual(match.scheduled_times, [4000, None])
        self.assertEqual(
            message.edit.await_args.kwargs["embed"]["description"],
            "<#987> **[Player 111](<https://discordapp.com/users/111?tab=wishlist>)** <t:4000:R>\n"
            "<#987> **[Player 222](<https://discordapp.com/users/222?tab=wishlist>)** <t:3500:R>\n",
        )

    @patch_sites(('elo_bot.extensions.match.dashboards.HelperTask', 'elo_bot.features.matches.resources.HelperTask'))
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_update_hosting_queue_embed_avoids_concurrent_message_fetches(
            self, mock_server_state_current, mock_helper_task):
        # Given an update that is still waiting for the queue embed message
        mock_server_state_current.return_value = MagicMock(
            hosting_queue_embed=MagicMock(channel=123, message=456)
        )
        message = MagicMock(embeds=[MagicMock(description="")])
        message.edit = AsyncMock()
        first_fetch_started = asyncio.Event()
        release_fetch = asyncio.Event()
        overlap_detected = asyncio.Event()
        active_fetches = 0

        async def fetch_message(_message_id: int) -> MagicMock:
            nonlocal active_fetches
            active_fetches += 1
            if active_fetches > 1:
                overlap_detected.set()
                release_fetch.set()
            first_fetch_started.set()
            with anyio.fail_after(5):
                await release_fetch.wait()
            active_fetches -= 1
            return message

        queue_channel = MagicMock()
        queue_channel.fetch_message = AsyncMock(side_effect=fetch_message)
        self.bot.fetch_channel = AsyncMock(return_value=queue_channel)
        mock_helper_task.find.return_value.sort.return_value.to_list = AsyncMock(return_value=[])

        # When the scheduler starts another update before the first one finishes
        async def run_scheduled_update() -> None:
            await self.cog.update_hosting_queue_embed.callback.func(self.cog)
            release_fetch.set()

        scheduled_update = ipy.Task(run_scheduled_update, ipy.IntervalTrigger(seconds=15))
        with anyio.fail_after(5):
            first_update = scheduled_update._fire(datetime.now())
            await first_fetch_started.wait()
            second_update = scheduled_update._fire(datetime.now())
            await asyncio.gather(first_update, second_update)

        # Then only the active update may fetch the Discord message
        self.assertFalse(overlap_detected.is_set())
        queue_channel.fetch_message.assert_awaited_once_with(456)

    @patch_sites(('elo_bot.extensions.match.sync_base_store_slots', 'elo_bot.extensions.match.base_store.sync_base_store_slots', 'elo_bot.extensions.match.dashboards.sync_base_store_slots'), new_callable=AsyncMock)
    @patch('elo_bot.extensions.match.hosting.is_raid_weekend', return_value=False)
    @patch_sites(('elo_bot.extensions.match.dashboards.Clan', 'elo_bot.features.matches.resources.Clan'))
    @patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match'))
    @patch.object(ServerState, "current", new_callable=AsyncMock)
    async def test_update_clan_availability_embed_shows_slots_outside_raid_weekend(
            self, mock_server_state_current, mock_match, mock_clan, mock_is_raid_weekend, mock_sync_slots):
        mock_server_state_current.return_value = MagicMock(
            clan_availability_embed=MagicMock(channel=123, message=456)
        )

        field = ipy.EmbedField(name="**Test Clan (Reserve) (#CLAN)**", value="Available")
        embed = ipy.Embed(
            title="**Clan Availability**",
            description="Matches started 30 minutes ago are likely to be finished.",
            fields=[field],
        )
        message = MagicMock(embeds=[embed], components=clan_availability_controls())
        message.edit = AsyncMock()
        channel = MagicMock()
        channel.fetch_message = AsyncMock(return_value=message)
        channel.guild.fetch_member = AsyncMock(return_value=MagicMock(id=123, display_name="Player"))
        self.bot.fetch_channel = AsyncMock(return_value=channel)

        clan = MagicMock()
        clan.tag = "#CLAN"
        clan.name = "Test Clan (Reserve)"
        clan.availability_str = "Available"
        clan.available_slots = ["Slot 2"]
        mock_clan.find_all.return_value.to_list = AsyncMock(return_value=[clan])

        stored_match = MagicMock(thread="987")
        stored_match.participants = [
            MagicMock(
                user_id="123",
                base_store=BaseStore(
                    clan_tag="#CLAN", slot="Slot 1", stored_at=3000000000
                ),
            )
        ]
        mock_match.find.return_value.to_list = AsyncMock(return_value=[stored_match])

        await self.cog.update_clan_availability_embed.callback.func(self.cog)

        mock_sync_slots.assert_awaited_once_with(bot=self.bot)
        message.edit.assert_awaited_once()
        payload = message.edit.await_args.kwargs["embed"]
        heading = "**[Test Clan (Reserve)](https://link.clashofclans.com/en?action=OpenClanProfile&tag=%23CLAN)**"
        self.assertFalse(payload.get("fields"))
        self.assertEqual(
            payload["description"],
            f"{heading}\nAvailable\nSlot 1: <#987> **[Player](<https://discordapp.com/users/123>)**",
        )

        message.embeds = [ipy.Embed.from_dict(payload)]
        message.edit.reset_mock()
        await self.cog.update_clan_availability_embed.callback.func(self.cog)
        message.edit.assert_not_awaited()

        stored_match.participants = []
        await self.cog.update_clan_availability_embed.callback.func(self.cog)
        message.edit.assert_awaited_once()
        self.assertEqual(message.edit.await_args.kwargs["embed"]["description"], f"{heading}\nAvailable")
        mock_is_raid_weekend.assert_not_called()
