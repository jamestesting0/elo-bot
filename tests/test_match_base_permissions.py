import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.extensions.match import MatchCommands
from elo_bot.db import BaseLink, Match, OverrideCode, Participant
from tests._patch_sites import patch_sites


BASE_LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AHELPER"
FUTURE_TIME = 3_000_000_000
MATCH_SITES = ('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')


class TestMatchBasePermissions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.bot = MagicMock()
        self.bot.user.id = 999
        self.bot.owner.id = 999_999
        self.bot.fetch_channel = AsyncMock()
        self.cog = MatchCommands(self.bot)

    @staticmethod
    def _context() -> MagicMock:
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 111
        ctx.channel.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        return ctx

    @staticmethod
    def _match() -> MagicMock:
        match = MagicMock(spec=Match)
        match.token = "TOKEN"
        match.thread = "123"
        match.thread_message_id = None
        match.base_submission = True
        match.is_autowin = False
        match.is_war = True
        match.times = [FUTURE_TIME, FUTURE_TIME]
        match.scheduled_times = [FUTURE_TIME, FUTURE_TIME]
        match.hosts = [None, None]
        match.final_districts = ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"]
        match.participants = [
            Participant(
                user_id="111",
                bases=[BaseLink(link=BASE_LINK, image="https://example.test/helper.webp"), None, None],
            ),
            Participant(user_id="222"),
        ]
        match.id = "MATCH"
        match.host_clans = [None, None]
        # `/match base remove` writes through a guarded update.
        match.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
        return match

    async def test_submit_button_omits_recorded_helper_base(self) -> None:
        # Given: the player's recorded match base also exists in the helper bank.
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.channel = None
        ctx.custom_id = "submit_bases|TOKEN"
        ctx.author.id = 111
        ctx.send = AsyncMock()
        ctx.send_modal = AsyncMock()
        match = self._match()
        match.thread = None

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=MagicMock(quality="Good"))
            # When: the player clicks the submit-bases button.
            await self.cog.submit_bases_button.callback.func(self.cog, ctx)

        # Then: only the empty district slots are editable, with their original IDs.
        ctx.send_modal.assert_awaited_once()
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual([component.custom_id for component in modal.components], ["Balloon Lagoon", "Dragon Cliffs"])
        self.assertEqual([component.label for component in modal.components], ["Balloon Lagoon", "Dragon Cliffs"])
        ctx.send.assert_not_awaited()

    async def test_submit_button_rejects_all_helper_bases_before_thread_work(self) -> None:
        # Given: every district already has a Helper base.
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.channel = None
        ctx.custom_id = "submit_bases|TOKEN"
        ctx.author.id = 111
        ctx.send = AsyncMock()
        ctx.send_modal = AsyncMock()
        match = self._match()
        match.participants[0].bases = [match.participants[0].bases[0]] * 3

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=MagicMock(quality="Good"))
            # When: the player clicks the submit button.
            await self.cog.submit_bases_button.callback.func(self.cog, ctx)

        # Then: an ephemeral rejection replaces the modal, with no state or thread changes.
        ctx.send_modal.assert_not_awaited()
        self.assertIn("helper", ctx.send.await_args.args[0].lower())
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.bot.fetch_channel.assert_not_awaited()
        match.get_pymongo_collection.return_value.update_one.assert_not_awaited()

    async def test_submit_button_prefills_non_helper_base(self) -> None:
        # Given: a recorded base has no non-Private entry in the Helper bank.
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.channel = None
        ctx.custom_id = "submit_bases|TOKEN"
        ctx.author.id = 111
        ctx.send_modal = AsyncMock()
        match = self._match()
        match.thread = None

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=None)
            # When: the player opens the modal.
            await self.cog.submit_bases_button.callback.func(self.cog, ctx)

        # Then: the recorded link remains editable and prefilled.
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual([component.custom_id for component in modal.components], ["Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"])
        self.assertEqual(modal.components[0].value, BASE_LINK)

    async def test_submit_modal_updates_original_slots_and_preserves_omitted_base(self) -> None:
        # Given: the first Helper slot was omitted and the other fields arrive out of order.
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.custom_id = "submit_bases_modal|TOKEN"
        ctx.author.id = 111
        ctx.author.mention = "<@111>"
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        match = self._match()
        original_base = match.participants[0].bases[0]
        match.participants[0].bases[2] = BaseLink(link="old", image="old-image")
        new_link = BASE_LINK.replace("%3A1%3AHELPER", "%3A3%3APRIVATE")
        message = MagicMock(embeds=[ipy.Embed()], components=[ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.GRAY, label="Submit Result", custom_id="submit_button|TOKEN"),
        )])
        message.author.id = 999
        message.edit = AsyncMock()
        thread = MagicMock(fetch_pinned_messages=AsyncMock(return_value=[message]))
        self.bot.fetch_channel.return_value = thread

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=None)
            # When: the remaining fields are submitted.
            await self.cog.submit_bases_modal.callback.func(self.cog, ctx, **{"Dragon Cliffs": "", "Balloon Lagoon": new_link})

        # Then: the correct slot is updated, the empty field clears, and the Helper base survives intact.
        write = match.get_pymongo_collection.return_value.update_one
        write.assert_awaited_once()
        self.assertEqual(set(write.await_args.args[1]["$set"]), {"participants.0.bases.1", "participants.0.bases.2"})
        self.assertIs(match.participants[0].bases[0], original_base)
        self.assertEqual(match.participants[0].bases[1].link, new_link)
        self.assertIsNone(match.participants[0].bases[2])
        message.edit.assert_awaited_once()
        self.assertIn("submitted", ctx.send.await_args.args[0])

    async def test_submit_modal_refuses_malformed_links_without_saving(self) -> None:
        # A link without "%" used to raise IndexError; an unknown district reported "your link is for None".
        for link in (BASE_LINK.split("%")[0], BASE_LINK.replace("%3A1%3AHELPER", "%3A99%3AHELPER")):
            with self.subTest(link=link):
                ctx = MagicMock(spec=ipy.ModalContext, custom_id="submit_bases_modal|TOKEN",
                                defer=AsyncMock(), send=AsyncMock())
                ctx.author.id = 111
                match = self._match()
                with patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model:
                    match_model.find_one = AsyncMock(return_value=match)
                    await self.cog.submit_bases_modal.callback.func(self.cog, ctx, **{"Balloon Lagoon": link})
                match.get_pymongo_collection.return_value.update_one.assert_not_awaited()
                self.assertIn("does not look like", ctx.send.await_args.args[0])

    async def test_submit_modal_accepts_recorded_helper_base_without_rechecking_it(self) -> None:
        # Given: the modal is prefilled with a Helper link already recorded for this match slot.
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.custom_id = "submit_bases_modal|TOKEN"
        ctx.author.id = 111
        ctx.author.mention = "<@111>"
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        match = self._match()
        match_message = MagicMock(embeds=[ipy.Embed()], components=[ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.GRAY, label="Submit Result", custom_id="submit_button|TOKEN"),
        )])
        match_message.author.id = 999
        match_message.edit = AsyncMock()
        thread = MagicMock()
        thread.fetch_pinned_messages = AsyncMock(return_value=[match_message])
        self.bot.fetch_channel.return_value = thread

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=MagicMock(quality="Good"))
            # When: the player submits the unchanged helper link from the modal.
            await self.cog.submit_bases_modal.callback.func(
                self.cog,
                ctx,
                **{"Barbarian Camp": BASE_LINK, "Balloon Lagoon": "", "Dragon Cliffs": ""},
            )

        match.get_pymongo_collection.return_value.update_one.assert_not_awaited()
        base_layout_model.find_one.assert_not_awaited()
        self.assertEqual(match.participants[0].bases[0].link, BASE_LINK)

    async def test_submit_modal_rejects_new_helper_base(self) -> None:
        # Given: the submitted Helper link is not already recorded for this match slot.
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.custom_id = "submit_bases_modal|TOKEN"
        ctx.author.id = 111
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        match = self._match()
        match.participants[0].bases[0] = None

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(return_value=MagicMock(quality="Good"))
            # When: the player submits the new Helper link.
            await self.cog.submit_bases_modal.callback.func(
                self.cog,
                ctx,
                **{"Barbarian Camp": BASE_LINK, "Balloon Lagoon": "", "Dragon Cliffs": ""},
            )

        # Then: Helper ownership is checked and the new link is rejected.
        match.get_pymongo_collection.return_value.update_one.assert_not_awaited()
        base_layout_model.find_one.assert_awaited_once()
        self.assertIn("helper", ctx.send.await_args.args[0].lower())
        self.assertIn("Barbarian Camp", ctx.send.await_args.args[0])

    async def test_submit_modal_accepts_a_private_saved_base(self) -> None:
        # Given: the submitted link exists only in the player's private base bank.
        ctx = MagicMock(spec=ipy.ModalContext)
        ctx.custom_id = "submit_bases_modal|TOKEN"
        ctx.author.id = 111
        ctx.author.mention = "<@111>"
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        match = self._match()
        match.participants[0].bases[0] = None
        match_message = MagicMock(embeds=[ipy.Embed()], components=[ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.GRAY, label="Submit Result", custom_id="submit_button|TOKEN"),
        )])
        match_message.author.id = 999
        match_message.edit = AsyncMock()
        thread = MagicMock()
        thread.fetch_pinned_messages = AsyncMock(return_value=[match_message])
        self.bot.fetch_channel.return_value = thread

        async def find_layout(_link_filter, quality_filter=None) -> MagicMock | None:
            return MagicMock(quality="Private") if quality_filter is None else None

        with (
            patch_sites(('elo_bot.features.hosting.live.live_start.Match', 'elo_bot.features.hosting.war.war_start.Match', 'elo_bot.features.base_store.match_adapters.Match', 'elo_bot.extensions.match.lifecycle.Match', 'elo_bot.extensions.match.bases.Match', 'elo_bot.extensions.match.base_store.Match', 'elo_bot.extensions.match.results.Match', 'elo_bot.extensions.match.result_store.Match', 'elo_bot.extensions.match.hosting.Match', 'elo_bot.extensions.match.settings.Match', 'elo_bot.extensions.match.dashboards.Match', 'elo_bot.features.queue.state.Match', 'elo_bot.features.matches.occupancy.Match', 'elo_bot.features.matches.resources.Match', 'elo_bot.features.matches.lifecycle.Match', 'elo_bot.features.matches.attack_bases.Match', 'elo_bot.features.results.recording.Match')) as match_model,
            patch_sites(('elo_bot.extensions.match.bases.BaseLayout', 'elo_bot.features.matches.attack_bases.BaseLayout', 'elo_bot.features.results.recording.BaseLayout')) as base_layout_model,
        ):
            match_model.find_one = AsyncMock(return_value=match)
            base_layout_model.find_one = AsyncMock(side_effect=find_layout)
            # When: the player submits their private saved link.
            await self.cog.submit_bases_modal.callback.func(
                self.cog,
                ctx,
                **{"Barbarian Camp": BASE_LINK, "Balloon Lagoon": "", "Dragon Cliffs": ""},
            )

        # Then: only helper-bank ownership is blocked.
        match.get_pymongo_collection.return_value.update_one.assert_awaited_once()
        self.assertEqual(match.participants[0].bases[0].link, BASE_LINK)

    async def remove(self, ctx: MagicMock, match: MagicMock, *, override_valid: bool = False, **options) -> str:
        """Run `/match base remove` and return its reply; `consume` records whether an override was spent."""
        self.consume = AsyncMock(return_value=True)
        with (
            patch_sites(MATCH_SITES) as match_model,
            patch.object(OverrideCode, "is_valid", new=AsyncMock(return_value=override_valid)),
            patch.object(OverrideCode, "consume", new=self.consume),
        ):
            match_model.find_one = AsyncMock(return_value=match)
            await self.cog.match_base_remove.callback.func(self.cog, ctx, **options)
        return ctx.send.await_args.args[0]

    @staticmethod
    def user(user_id: int) -> MagicMock:
        return MagicMock(id=user_id, mention=f"<@{user_id}>")

    @staticmethod
    def as_caller(ctx: MagicMock, user_id: int, *, staff: bool = False) -> MagicMock:
        ctx.author.id = user_id
        ctx.author.has_role.side_effect = lambda role: staff and role in LVL2_ROLES
        return ctx

    def opponent_with_base(self, match: MagicMock) -> BaseLink:
        base = BaseLink(link=BASE_LINK, image="https://example.test/opponent.webp")
        match.participants[1].bases = [base, None, None]
        return base

    async def test_who_may_remove_whose_bases(self) -> None:
        all_removed = f"{SUCCESS_EMOJI} You have successfully removed all bases submitted by <@{{}}>!"
        cases = [
            # (caller, staff, player option, expected reply, side whose bases are cleared)
            ("player, blank player", 111, False, None, all_removed.format(111), 0),
            ("staff player names self", 111, True, 111, all_removed.format(111), 0),
            ("player names opponent", 111, False, 222, f"{ERROR_EMOJI} You can only remove your own bases.", None),
            ("staff player names opponent", 111, True, 222, f"{ERROR_EMOJI} You can only remove your own bases.", None),
            ("staff, blank player", 333, True, None, f"{ERROR_EMOJI} Select the player whose bases to remove.", None),
            ("staff names a player", 333, True, 222, all_removed.format(222), 1),
            ("staff names a stranger", 333, True, 444, f"{ERROR_EMOJI} <@444> is not a player in this match.", None),
            ("owner names a player", 999_999, False, 222, all_removed.format(222), 1),
            ("anyone else", 333, False, 222, f"{ERROR_EMOJI} You do not have permission to run this command!", None),
        ]
        for label, caller, staff, target, expected, cleared in cases:
            with self.subTest(label):
                match = self._match()
                opponent_base = self.opponent_with_base(match)
                own_base = match.participants[0].bases[0]
                ctx = self.as_caller(self._context(), caller, staff=staff)
                options = {} if target is None else {"player": self.user(target)}
                self.assertEqual(await self.remove(ctx, match, **options), expected)
                self.assertEqual(match.participants[0].bases[0], None if cleared == 0 else own_base)
                self.assertEqual(match.participants[1].bases[0], None if cleared == 1 else opponent_base)
                self.assertEqual(match.get_pymongo_collection.return_value.update_one.await_count, 0 if cleared is None else 1)

    async def test_override_relaxes_timing_but_never_ownership(self) -> None:
        # Given: the opponent's district result is stored, so only an override code allows removal.
        match = self._match()
        opponent_base = self.opponent_with_base(match)
        match.participants[0].result = [None, None, None]
        match.participants[1].result = ["3.100", None, None]
        ctx = self.as_caller(self._context(), 111)
        # When: the player aims a valid override at the opponent's base.
        reply = await self.remove(ctx, match, override_valid=True, player=self.user(222), district="Barbarian Camp")
        # Then: ownership still holds and the code is not spent.
        self.assertEqual(reply, f"{ERROR_EMOJI} You can only remove your own bases.")
        self.assertIs(match.participants[1].bases[0], opponent_base)
        self.consume.assert_not_awaited()
        # When: they use it on their own base, the finished guard is relaxed and the code is spent.
        reply = await self.remove(self._context(), match, override_valid=True, district="Barbarian Camp")
        self.assertEqual(reply, f"{SUCCESS_EMOJI} You have successfully removed <@111>'s base for **Barbarian Camp**")
        self.assertIsNone(match.participants[0].bases[0])
        self.consume.assert_awaited_once()

    async def test_finished_district_refuses_without_an_override(self) -> None:
        match = self._match()
        match.participants[1].result = ["3.100", None, None]
        own_base = match.participants[0].bases[0]
        reply = await self.remove(self._context(), match, district="Barbarian Camp")
        self.assertEqual(reply, f"{ERROR_EMOJI} You cannot remove a base once the match has been finished.")
        self.assertIs(match.participants[0].bases[0], own_base)
        match.get_pymongo_collection.return_value.update_one.assert_not_awaited()

    async def test_an_assigned_host_before_the_start_does_not_count_as_started(self) -> None:
        # The Host button assigns a host before the start; only hosting that began protects the bases.
        for is_war, hosts in ((True, [None, "333"]), (False, ["333", None])):
            with self.subTest(is_war=is_war):
                match = self._match()
                match.is_war, match.hosts = is_war, hosts
                reply = await self.remove(self._context(), match, district="Barbarian Camp")
                self.assertEqual(reply, f"{SUCCESS_EMOJI} You have successfully removed <@111>'s base for **Barbarian Camp**")
                self.assertIsNone(match.participants[0].bases[0])
                match.get_pymongo_collection.return_value.update_one.assert_awaited_once()

    async def test_started_hosting_refuses_even_with_an_override(self) -> None:
        # War bases are attacked on the opponent's side, so the opponent's start protects them; a player's own
        # side starting does not. A live match protects both players' bases once it starts.
        for is_war, started_side, refused in ((True, 1, True), (True, 0, False), (False, 0, True)):
            with self.subTest(is_war=is_war, started_side=started_side):
                match = self._match()
                match.is_war = is_war
                match.scheduled_times = [None, None]
                match.times = [None, None]
                match.times[started_side] = FUTURE_TIME
                match.hosts = [None, None]
                match.hosts[started_side] = "333"
                own_base = match.participants[0].bases[0]
                reply = await self.remove(self._context(), match, override_valid=True)
                if refused:
                    self.assertEqual(reply, f"{ERROR_EMOJI} You cannot remove bases after the match has started.")
                    self.assertIs(match.participants[0].bases[0], own_base)
                    match.get_pymongo_collection.return_value.update_one.assert_not_awaited()
                    self.consume.assert_not_awaited()
                else:
                    self.assertEqual(reply, f"{SUCCESS_EMOJI} You have successfully removed all bases submitted by <@111>!")
                    self.assertEqual(match.participants[0].bases, [None, None, None])

    async def test_scheduled_bases_can_be_removed_before_the_start(self) -> None:
        # A schedule alone does not protect bases: one district, then all of them.
        for is_war in (True, False):
            with self.subTest(is_war=is_war):
                match = self._match()
                match.is_war = is_war
                match.participants[0].bases[1] = BaseLink(link=BASE_LINK, image="https://example.test/second.webp")
                await self.remove(self._context(), match, district="Barbarian Camp")
                self.assertIsNone(match.participants[0].bases[0])
                self.assertIsNotNone(match.participants[0].bases[1])
                await self.remove(self._context(), match)
                self.assertEqual(match.participants[0].bases, [None, None, None])


if __name__ == "__main__":
    unittest.main()
