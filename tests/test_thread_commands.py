import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

sys.path.append(os.getcwd())

from elo_bot.extensions.match import MatchCommands
from elo_bot.features.matches.lifecycle import confirm_match
from elo_bot.extensions.thread import ThreadCommands
from elo_bot.config.ids import FINAL_CHANNEL, LVL1_ROLES, MATCH_CHANNEL, STAFF_ROLE
from elo_bot.db import BaseStore, Participant
from elo_bot.config.emojis import ERROR_EMOJI
from tests._contexts import PROMPT_CANCEL, PROMPT_CONFIRM, prompt_context
from tests._patch_sites import patch_sites
from tests._thread_cleanup_fakes import stub_thread_cleanup_journal
import elo_bot.features.matches.lifecycle as lifecycle_module


class TestThreadCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stub_thread_cleanup_journal(self)
        self.bot = MagicMock()
        self.bot.ext = {}
        self.cog = ThreadCommands(self.bot)
        self.match_cog = MatchCommands(self.bot)

    async def test_initial_match_message_offers_staff_store_and_submit_result(self):
        # Given a confirmed match ready for its private thread.
        first_participant = MagicMock(user_id="111", districts=["D1", "D2", "D3"], submit_bases=False)
        second_participant = MagicMock(user_id="222", districts=["D1", "D2", "D3"], submit_bases=False)
        match = MagicMock(
            token_districts={}, token_protections={}, token_challenge_use=None,
            participants=[first_participant, second_participant],
            base_submission=False,
            thread=None,
        )
        match.save_changes = match.set = AsyncMock()
        match.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=1))

        first_player = MagicMock(mention="<@111>")
        first_player.__str__.return_value = "First Player"
        second_player = MagicMock(mention="<@222>")
        second_player.__str__.return_value = "Second Player"

        initial_message = MagicMock(id=456, content="<@111>\n<@222>")
        initial_message.edit = AsyncMock()
        initial_message.pin = AsyncMock()
        thread = MagicMock(id=321)
        thread.send = AsyncMock(return_value=initial_message)
        match_channel = MagicMock()
        match_channel.create_private_thread = AsyncMock(return_value=thread)
        match_channel.fetch_active_threads = AsyncMock(return_value=MagicMock(threads=[]))
        self.bot.fetch_channel = AsyncMock(return_value=match_channel)
        self.bot.fetch_user = AsyncMock(side_effect=[first_player, second_player])
        command_client = ipy.Client()
        command_client.load_extension("elo_bot.extensions.timestamp")
        command_id = 123456789012345678
        command_client.update_command_cache(ipy.GLOBAL_SCOPE, "timestamp", ipy.Snowflake(command_id))
        self.bot.interactions_by_scope = command_client.interactions_by_scope
        self.bot.mention_command = command_client.mention_command

        # When the match thread and its initial message are created.
        with (
                patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
                patch.object(lifecycle_module.random, "choice", return_value=[0, 1, 0]),
        ):
            match_model.find_one = AsyncMock(return_value=match)
            await confirm_match(self.bot, "TOKEN")

        # Then staff may store either player's result above Submit Result, so a war played without a bot
        # schedule or start can be stored side by side.
        action_rows = thread.send.await_args.kwargs["components"]
        select = action_rows[0].components[0]
        self.assertEqual("opening_store|TOKEN", select.custom_id)
        self.assertEqual("📥 Store a player's result", select.placeholder)
        self.assertEqual([("First Player", "0"), ("Second Player", "1")],
                         [(option.label, option.value) for option in select.options])
        self.assertEqual(
            [(button.label, button.custom_id) for button in action_rows[1].components],
            [("Submit Result", "submit_button|TOKEN")],
        )
        scheduling = next(field for field in thread.send.await_args.kwargs["embed"].fields
                          if field.name == "**Scheduling**")
        self.assertIn(f"</timestamp:{command_id}>", scheduling.value)
        self.assertIn("[HammerTime](https://old.hammertime.cyou/en-GB)", scheduling.value)

    async def test_initial_match_message_notes_loaded_preset_bases(self):
        # Given one valid preset and one expired preset for the assigned districts.
        first_participant = MagicMock(user_id="111", districts=["D1", "D2", "D3"], submit_bases=False)
        second_participant = MagicMock(user_id="222", districts=["D1", "D2", "D3"], submit_bases=False)
        match = MagicMock(
            token_districts={}, token_protections={}, token_challenge_use=None,
            participants=[first_participant, second_participant],
            base_submission=True,
            thread=None,
        )
        match.save_changes = match.set = AsyncMock()
        match.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=1))

        valid_preset = MagicMock(
            link="https://example.test/valid",
            image_url="https://example.test/valid.png",
            expiration_date=9_999_999_999,
        )
        expired_preset = MagicMock(
            link="https://example.test/expired",
            image_url="https://example.test/expired.png",
            expiration_date=1,
        )
        preset_players = [
            MagicMock(base_presets={"D1": valid_preset}),
            MagicMock(base_presets={"D2": expired_preset}),
        ]

        discord_players = [
            MagicMock(id=111, mention="<@111>", display_name="First Player"),
            MagicMock(id=222, mention="<@222>", display_name="Second Player"),
        ]
        discord_players[0].__str__.return_value = "First Player"
        discord_players[1].__str__.return_value = "Second Player"

        initial_message = MagicMock(id=456, content="<@111>\n<@222>")
        initial_message.edit = AsyncMock()
        initial_message.pin = AsyncMock()
        thread = MagicMock(id=321)
        thread.send = AsyncMock(return_value=initial_message)
        match_channel = MagicMock()
        match_channel.create_private_thread = AsyncMock(return_value=thread)
        match_channel.fetch_active_threads = AsyncMock(return_value=MagicMock(threads=[]))
        self.bot.fetch_channel = AsyncMock(return_value=match_channel)
        self.bot.fetch_user = AsyncMock(side_effect=discord_players)
        command_client = ipy.Client()
        command_client.load_extension("elo_bot.extensions.timestamp")
        self.bot.interactions_by_scope = command_client.interactions_by_scope
        self.bot.mention_command = command_client.mention_command

        # When the match thread and its initial embed are created.
        with (
                patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
                patch_sites(('elo_bot.features.hosting.war.war_start.Player', 'elo_bot.extensions.match.queue.Player', 'elo_bot.extensions.match.lifecycle.Player', 'elo_bot.extensions.match.results.Player', 'elo_bot.extensions.match.hosting.Player', 'elo_bot.features.queue.state.Player', 'elo_bot.features.queue.matching.Player', 'elo_bot.features.matches.lifecycle.Player', 'elo_bot.features.matches.attack_bases.Player', 'elo_bot.features.results.recording.Player')) as player_model,
                patch.object(lifecycle_module.random, "choice", return_value=[0, 1, 0]),
                patch.object(lifecycle_module, "BaseLayout") as layouts,
        ):
            # Presets are used as their layouts are now, so both still exist.
            layouts.find.return_value.to_list = AsyncMock(return_value=[valid_preset, expired_preset])
            match_model.find_one = AsyncMock(return_value=match)
            player_model.find_one = AsyncMock(side_effect=preset_players)
            await confirm_match(self.bot, "TOKEN")

        # Then only the player whose preset was loaded is identified in Notes.
        embed = thread.send.await_args.kwargs["embed"]
        notes = next(field for field in embed.fields if field.name == "**Notes**")
        self.assertEqual(notes.value, "- **[First Player](<https://discordapp.com/users/111>)** has preset bases.")
        scheduling = next(field for field in embed.fields if field.name == "**Scheduling**")
        self.assertIn("`/timestamp`", scheduling.value)
        self.assertNotIn("</timestamp:", scheduling.value)

    async def test_delete_thread_button_allows_staff_roles_before_or_after_rename(self):
        for role, channel_name in ((LVL1_ROLES[2], "🟡 Match Thread"), (STAFF_ROLE, "🔴 Match Thread")):
            with self.subTest(role=role, channel_name=channel_name):
                ctx = MagicMock(spec=ipy.ComponentContext)
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock(return_value=MagicMock(id=123))
                ctx.payload_role_ids = frozenset({role})  # the roles the click's own payload carried
                ctx.channel.name = channel_name
                prompt_context(ctx, self.bot)
                response = MagicMock(custom_id=PROMPT_CANCEL)
                response.edit_origin = AsyncMock()
                self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=response))

                await self.match_cog.delete_thread_button.callback.func(self.match_cog, ctx)

                self.bot.wait_for_component.assert_awaited_once()
                response.edit_origin.assert_awaited_once()

    async def test_delete_thread_needs_the_staff_role_in_both_clicks_payloads(self):
        # The cached member can show a staff role the click's own payload did not carry; only payloads count.
        for label, opened, confirmed in (("revoked before the click", frozenset(), frozenset({STAFF_ROLE})),
                                         ("revoked before Confirm", frozenset({STAFF_ROLE}), frozenset())):
            with self.subTest(label), patch("elo_bot.features.matches.thread_cleanup.asyncio.sleep", new=AsyncMock()):
                ctx = MagicMock(spec=ipy.ComponentContext, custom_id="delete_thread|TOKEN")
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock(return_value=MagicMock(id=123))
                ctx.author.roles = [MagicMock(id=STAFF_ROLE)]
                ctx.payload_role_ids = opened
                ctx.channel.delete = AsyncMock()
                prompt_context(ctx, self.bot)
                confirm = MagicMock(custom_id=PROMPT_CONFIRM, payload_role_ids=confirmed, defer=AsyncMock(),
                                    edit_origin=AsyncMock())
                self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=confirm))

                await self.match_cog.delete_thread_button.callback.func(self.match_cog, ctx)

                ctx.channel.delete.assert_not_awaited()
                refusal = (ctx.send.await_args.args[0] if not opened
                           else confirm.edit_origin.await_args.kwargs["content"])
                self.assertTrue(refusal.startswith(str(ERROR_EMOJI)))

    async def test_thread_delete_check_is_lvl1_only(self):
        # Given separate level-1 and level-2-only callers.
        lvl1_ctx = MagicMock(spec=ipy.SlashContext)
        lvl1_ctx.author.has_role.side_effect = lambda role_id: int(role_id) == LVL1_ROLES[2]
        lvl2_ctx = MagicMock(spec=ipy.SlashContext)
        lvl2_ctx.author.has_role.side_effect = lambda role_id: int(role_id) == STAFF_ROLE
        command_check = self.cog.thread_delete.checks[0]

        # When the command authorization check runs.
        lvl1_allowed = await command_check(lvl1_ctx)
        lvl2_allowed = await command_check(lvl2_ctx)

        # Then only the level-1 caller is authorized.
        self.assertTrue(lvl1_allowed)
        self.assertFalse(lvl2_allowed)

    async def test_thread_delete_allows_thread_outside_match_categories(self):
        # Given a thread outside the configured match and support categories.
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock(return_value=MagicMock(id=123))
        ctx.channel.name = "Project Thread"
        ctx.channel.parent_channel.id = 999
        prompt_context(ctx, self.bot)
        response = MagicMock(custom_id=PROMPT_CANCEL)
        response.edit_origin = AsyncMock()
        self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=response))

        # When an authorized caller invokes /thread delete there.
        await self.cog.thread_delete.callback.func(self.cog, ctx)

        # Then the normal deletion confirmation is offered.
        self.bot.wait_for_component.assert_awaited_once()
        response.edit_origin.assert_awaited_once()

    async def test_a_recorded_match_thread_can_be_deleted_before_it_turns_red(self):
        # The 🔴 rename can lag or fail; the recorded result already finishes the match.
        with patch("elo_bot.extensions.thread.Match") as matches:
            matches.find_one = AsyncMock(return_value=MagicMock(final_id=None, recorded_match_id="recorded"))
            ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock(return_value=MagicMock(id=1)))
            ctx.channel.name = "🟢 Player A vs. Player B"
            ctx.channel.parent_channel.id = MATCH_CHANNEL
            prompt_context(ctx, self.bot)
            response = MagicMock(custom_id=PROMPT_CANCEL, edit_origin=AsyncMock())
            self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=response))
            await self.cog.thread_delete.callback.func(self.cog, ctx)
        self.bot.wait_for_component.assert_awaited_once()

    async def test_unfinished_final_thread_can_be_deleted_only_after_its_final_closes(self):
        # Superseded and replaced Final attempts never get the red status, so the Final's state decides.
        match = MagicMock(final_id="a" * 24)
        for active, offered in ((True, False), (False, True)):
            with self.subTest(active=active), \
                    patch("elo_bot.extensions.thread.Match") as matches, \
                    patch("elo_bot.extensions.thread.EloFinal") as finals:
                matches.find_one = AsyncMock(return_value=match)
                finals.get = AsyncMock(return_value=MagicMock(active=active))
                ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock(return_value=MagicMock(id=1)))
                ctx.channel.name = "🟡 QF1 · A vs. B"
                ctx.channel.parent_channel.id = FINAL_CHANNEL
                prompt_context(ctx, self.bot)
                response = MagicMock(custom_id=PROMPT_CANCEL, edit_origin=AsyncMock())
                self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=response))
                await self.cog.thread_delete.callback.func(self.cog, ctx)
                self.assertEqual(self.bot.wait_for_component.await_count, int(offered))

    @patch("elo_bot.features.matches.thread_cleanup.remove_helper_task", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.clear_match_base_stores", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.free_clan", new_callable=AsyncMock)
    @patch_sites(("elo_bot.extensions.thread.Match", "elo_bot.features.matches.thread_cleanup.Match"))
    async def test_thread_delete_cleans_up_an_unreserved_match_without_releasing_slots(
            self, mock_match, mock_free_match_clans, mock_clear_base_stores, mock_remove_helper_task):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        ctx.channel.name = "🔴 Match Thread"
        ctx.channel.parent_channel.id = MATCH_CHANNEL
        ctx.channel.delete = AsyncMock()
        ctx.author.id = 999

        prompt = MagicMock(id=123)
        ctx.send.return_value = prompt
        prompt_context(ctx, self.bot)
        res = MagicMock(spec=ipy.ComponentContext)
        res.custom_id = PROMPT_CONFIRM
        res.channel.id = 987
        self.bot.wait_for_component = AsyncMock(return_value=MagicMock(ctx=res))

        match = MagicMock(token_districts={}, token_protections={}, token_challenge_use=None, token="TOKEN", thread="987", result_operation=None, autowin_winner_id=None,
                          participants=[Participant(user_id="123"), Participant(user_id="456")])
        match.host_clans = ["#CLAN", None]
        match.final_result_operation = match.result_operation = match.autowin_winner_id = None
        match.delete = AsyncMock()
        collection = match.get_pymongo_collection.return_value
        collection.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
        mock_match.find_one = AsyncMock(return_value=match)

        with patch("elo_bot.features.matches.thread_cleanup.asyncio.sleep", new=AsyncMock()):
            await self.cog.thread_delete.callback.func(self.cog, ctx)

        mock_clear_base_stores.assert_not_awaited()
        # The countdown replaces the prompt and its buttons.
        res.defer.assert_awaited_once_with(edit_origin=True)
        self.assertEqual(res.edit_origin.await_args.kwargs["components"], [])
        ctx.edit.assert_not_awaited()
        mock_free_match_clans.assert_awaited_once_with("#CLAN", expected_thread="987")
        match.delete.assert_not_awaited()
        collection.delete_one.assert_awaited_once()
        ctx.channel.delete.assert_awaited_once()
        self.assertEqual(mock_remove_helper_task.await_count, 2)

    @patch("elo_bot.features.matches.thread_cleanup.remove_helper_task", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.free_clan", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.clear_match_base_stores", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.Match")
    async def test_on_thread_delete_releases_reservations_before_cleanup(
            self, mock_match, mock_clear_base_stores, mock_free_match_clans, _mock_remove_helper_task):
        thread = MagicMock()
        thread.id = 987
        thread.parent_channel.id = MATCH_CHANNEL
        event = MagicMock(thread=thread)

        match = MagicMock(token_districts={}, token_protections={}, token_challenge_use=None)
        match.thread = "987"
        match.is_war = False
        match.host_clans = ["#CLAN", None]
        store = BaseStore(clan_tag="#CLAN", slot="Slot 1", reservation_id="held")
        match.participants = [Participant(user_id="123", base_store=store, opponent_bases_stored=True),
                              Participant(user_id="456")]
        match.host_clans = ["#CLAN", None]
        match.final_result_operation = match.result_operation = match.autowin_winner_id = None
        match.delete = AsyncMock()
        collection = match.get_pymongo_collection.return_value
        collection.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
        mock_match.find_one = AsyncMock(return_value=match)

        async def release(*_args, **_kwargs):
            for participant in match.participants:
                participant.base_store = None
                participant.opponent_bases_stored = False

        mock_clear_base_stores.side_effect = release
        await self.cog.on_thread_delete.callback(self.cog, event)

        mock_clear_base_stores.assert_awaited_once_with(
            match, reset_stored_flags=True, bot=self.bot, reason="thread_deleted",
        )
        mock_free_match_clans.assert_awaited_once_with("#CLAN", expected_thread="987")
        match.delete.assert_not_awaited()
        collection.delete_one.assert_awaited_once()
        self.assertEqual(_mock_remove_helper_task.await_count, 2)
        self.assertIsNone(match.participants[0].base_store)
        self.assertFalse(match.participants[0].opponent_bases_stored)

    @patch("elo_bot.features.matches.thread_cleanup.remove_helper_task", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.free_clan", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.clear_match_base_stores", new_callable=AsyncMock)
    @patch("elo_bot.features.matches.thread_cleanup.Match")
    async def test_on_thread_delete_accepts_uncached_thread_id(
            self, mock_match, mock_clear_base_stores, mock_free_match_clans, _mock_remove_helper_task):
        event = MagicMock(thread="987")
        match = MagicMock(
            token_districts={}, token_protections={}, token_challenge_use=None,
            thread="987",
            participants=[Participant(user_id="123"), Participant(user_id="456")],
        )
        match.host_clans = ["#CLAN", None]
        match.final_result_operation = match.result_operation = match.autowin_winner_id = None
        match.delete = AsyncMock()
        collection = match.get_pymongo_collection.return_value
        collection.delete_one = AsyncMock(return_value=MagicMock(deleted_count=1))
        mock_match.find_one = AsyncMock(return_value=match)

        await self.cog.on_thread_delete.callback(self.cog, event)

        mock_match.find_one.assert_awaited_once()
        mock_clear_base_stores.assert_not_awaited()
        mock_free_match_clans.assert_awaited_once_with("#CLAN", expected_thread="987")
        collection.delete_one.assert_awaited_once()
        self.assertEqual(_mock_remove_helper_task.await_count, 2)


if __name__ == "__main__":
    unittest.main()
