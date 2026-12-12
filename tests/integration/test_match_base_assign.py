import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.config.emojis import IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import STAFF_ROLE
from elo_bot.db import BaseLayout, BaseLink, Match, Participant
from elo_bot.db.player_models import HelperBasePool
from elo_bot.extensions.match import MatchCommands
from tests.integration._final_fixture import FinalMongoCase


class TestMatchBaseAssign(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = MagicMock(ext={}, owner=SimpleNamespace(id=9), fetch_user=AsyncMock(
            return_value=SimpleNamespace(mention="<@2>")))
        self.cog = MatchCommands(self.bot)
        self.match = await Match(
            token="assign", thread="777", matched_time=1, primary_base_quality="Good", secondary_base_quality="Good",
            final_districts=["Barbarian Camp", "Golem Quarry", "Dragon Cliffs"],
            participants=[Participant(user_id="1"), Participant(user_id="2")],
        ).insert()

    def context(self, actor=9, button=None, staff=True):
        ctx = MagicMock(spec=ipy.ComponentContext if button else ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        ctx.channel.id = 777
        ctx.channel.created_at = datetime.now(UTC)
        ctx.author.id = actor
        ctx.author.has_role.side_effect = lambda role: staff and role == STAFF_ROLE
        ctx.guild.fetch_member = AsyncMock(side_effect=lambda u: SimpleNamespace(display_name={"1": "James", "2": "Ada"}[u]))
        if button:
            ctx.custom_id = button
        return ctx

    async def layout(self, index, label, builder=None):
        return await BaseLayout(district=self.match.final_districts[index], quality="Good", link=f"https://base/{label}",
                                image_url="https://base/image", builder_id=builder, expiration_date=4102444800).insert()

    async def assign(self, actor=9, **options):
        ctx = self.context(actor)
        await self.cog.match_base_assign.callback.func(self.cog, ctx, **options)
        ctx.defer.assert_awaited_once_with(ephemeral=True)
        ctx.send.assert_awaited_once()
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        return ctx.send.await_args

    async def test_single_attacker_preserves_submission_and_retries_only_the_gap(self):
        original = BaseLink(link="https://submitted", image="image")
        await self.match.set({"participants.1.bases.1": original.model_dump()})
        await self.layout(0, "own", builder="1")
        base = await self.layout(0, "eligible")
        receipt = (await self.assign(attacker=0)).kwargs
        self.assertEqual(receipt["content"],
                         f"{IMPORTANT_EMOJI} **Bases incomplete for** **[James](<https://discordapp.com/users/1?tab=wishlist>)**\n"
                         "Barbarian Camp · Assigned\nGolem Quarry · Already set\nDragon Cliffs · **Unfilled**")
        saved = await Match.get(self.match.id)
        self.assertEqual(saved.participants[0].bases, [None] * 3)
        self.assertEqual(saved.participants[1].bases[1:], [original, None])
        self.assertEqual(saved.normal_helper_assignments["1:0"].layout_id, base.id)
        self.assertIsNone(saved.normal_helper_assignments["1:0"].first_handoff_attempt_at)
        await self.layout(2, "last")
        retry = (await self.assign(attacker=0)).kwargs
        self.assertTrue(retry["content"].startswith(f"{SUCCESS_EMOJI} **Bases assigned for**"))
        self.assertIn("Dragon Cliffs · Assigned", retry["content"])
        again = (await self.assign(attacker=0)).kwargs
        self.assertIn("Bases already set for", again["content"])
        self.assertEqual((await HelperBasePool.get("Barbarian Camp:Good")).picks, 1)
        self.assertEqual((await HelperBasePool.get("Dragon Cliffs:Good")).picks, 1)
        self.assertEqual((await Match.get(self.match.id)).normal_helper_assignments["1:0"],
                         saved.normal_helper_assignments["1:0"])

    async def test_both_uses_the_paired_draw_once_even_with_concurrent_requests(self):
        for i in range(3):
            await self.layout(i, f"{i}-a", builder="2")
            await self.layout(i, f"{i}-b")
        async with asyncio.timeout(10):
            results = await asyncio.gather(self.assign(8), self.assign(8))
        self.assertCountEqual([c.kwargs["content"].count(" · Assigned") for c in results], [6, 0])
        for result in results:
            self.assertEqual(result.kwargs["components"], [])
            self.assertNotIn("https://base/", result.kwargs["content"])
        saved = await Match.get(self.match.id)
        for i, district in enumerate(saved.final_districts):
            self.assertEqual(saved.participants[1].bases[i].link, f"https://base/{i}-a")
            self.assertEqual(saved.participants[0].bases[i].link, f"https://base/{i}-b")
            self.assertEqual((await HelperBasePool.get(f"{district}:Good")).picks, 2)

    async def test_view_checks_current_host_and_owner_and_records_only_a_real_handoff(self):
        base = await self.layout(0, "base")
        await self.match.set({"hosts": [None, "8"], "scheduled_times": [None, 4102444800],
                              "times": [None, 4102444800]})
        receipt = (await self.assign(8, attacker=1)).kwargs
        button = receipt["components"][0].components[0].custom_id
        for actor, staff in ((7, True), (8, False)):
            click = self.context(actor, button, staff)
            await self.cog.assigned_bases_button.callback.func(self.cog, click)
            self.assertNotIn("embeds", click.send.await_args.kwargs)
        await self.match.set({"hosts": [None, None]})
        click = self.context(8, button)
        await self.cog.assigned_bases_button.callback.func(self.cog, click)
        self.assertNotIn("embeds", click.send.await_args.kwargs)
        self.assertEqual((await BaseLayout.get(base.id)).normal_helper_handoffs, {})
        await self.match.set({"hosts": [None, "8"]})
        click = self.context(8, button)
        await self.cog.assigned_bases_button.callback.func(self.cog, click)
        self.assertIn(base.link, click.send.await_args.kwargs["embeds"][0].description)
        self.assertTrue(click.send.await_args.kwargs["ephemeral"])
        self.assertEqual(set((await BaseLayout.get(base.id)).normal_helper_handoffs), {"2"})

    async def test_locked_or_pending_side_never_consumes_rotation(self):
        await self.layout(0, "one")
        self.assertIn("outside this match", (await self.assign(1, attacker=0)).args[0])
        for field, value in (("participants.1.submit_bases", True), ("participants.0.opponent_bases_stored", True),
                             ("times.0", 10), ("participants.0.result.0", "2.75"), ("recorded_match_id", "5")):
            with self.subTest(field=field):
                await self.match.set({field: value})
                self.assertNotIn("content", (await self.assign(attacker=0)).kwargs)
                await self.match.set({field: None if value is not True else False})
        saved = await Match.get(self.match.id)
        self.assertFalse(any(saved.participants[1].bases))
        self.assertIsNone(saved.participants[1].secondary_base_index)
        self.assertIsNone(await HelperBasePool.get("Barbarian Camp:Good"))

    async def test_failed_counter_write_rolls_back_bases_and_secondary_slot(self):
        await self.layout(0, "one")
        with patch.object(HelperBasePool, "get_pymongo_collection", return_value=MagicMock(
                find_one=AsyncMock(return_value=None), update_one=AsyncMock(side_effect=PyMongoError("write failed")))):
            response = await self.assign(attacker=0)
        self.assertIn("Could not verify", response.args[0])
        saved = await Match.get(self.match.id)
        self.assertFalse(any(saved.participants[1].bases))
        self.assertIsNone(saved.participants[1].secondary_base_index)
        self.assertEqual(saved.normal_helper_assignments, {})

    async def test_renewal_does_not_expose_an_assigned_link_in_the_submission_modal(self):
        layout = await self.layout(0, "original")
        await self.assign(attacker=0)
        await layout.set({"link": "https://base/renewed", "previous_links": [layout.link]})
        ctx = self.context(2, "submit_bases|assign", staff=False)
        ctx.send_modal = AsyncMock()
        await self.cog.submit_bases_button.callback.func(self.cog, ctx)
        modal = ctx.send_modal.await_args.args[0]
        self.assertEqual([field.custom_id for field in modal.components], self.match.final_districts[1:])

    async def test_old_blank_submission_form_cannot_clear_a_new_assignment(self):
        layout = await self.layout(0, "assigned")
        await self.assign(attacker=0)
        ctx = self.context(2, "submit_bases_modal|assign", staff=False)
        self.bot.fetch_channel = AsyncMock()
        with patch("elo_bot.extensions.match.bases.find_match_thread_announcement", return_value=None):
            await self.cog.submit_bases_modal.callback.func(self.cog, ctx, **{"Barbarian Camp": ""})
        saved = await Match.get(self.match.id)
        self.assertEqual(saved.participants[1].bases[0].link, layout.link)
        self.assertIn("Helper", ctx.send.await_args.args[0])
        self.bot.fetch_channel.assert_not_awaited()

    async def test_submission_can_still_fill_an_unassigned_district(self):
        layout = await self.layout(2, "assigned")
        await self.assign(attacker=0)
        link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ASUBMITTED"
        ctx = self.context(2, "submit_bases_modal|assign", staff=False)
        self.bot.fetch_channel = AsyncMock()
        with patch("elo_bot.extensions.match.bases.find_match_thread_announcement", return_value=None):
            await self.cog.submit_bases_modal.callback.func(self.cog, ctx, **{"Barbarian Camp": link})
        saved = await Match.get(self.match.id)
        self.assertEqual([b.link if b else None for b in saved.participants[1].bases], [link, None, layout.link])
        self.assertEqual(saved.normal_helper_assignments["1:2"].layout_id, layout.id)
        self.assertIn("saved", ctx.send.await_args.args[0])

    async def test_one_started_side_blocks_live_but_does_not_lock_the_other_war_attack(self):
        layout = await self.layout(0, "eligible")
        await self.match.set({"times.1": 10, "is_war": False})
        self.assertIn("started", (await self.assign(attacker=0)).args[0])
        await self.match.set({"is_war": True})
        self.assertIn("started", (await self.assign()).args[0])
        self.assertIsNone(await HelperBasePool.get("Barbarian Camp:Good"))
        await self.assign(attacker=0)
        saved = await Match.get(self.match.id)
        self.assertEqual(saved.participants[1].bases[0].link, layout.link)
        self.assertFalse(any(saved.participants[0].bases))

    async def test_assignment_committed_during_submission_wins(self):
        layout = await self.layout(0, "assigned")
        ctx = self.context(2, staff=False)
        link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3ASUBMITTED"

        async def assign_during_validation(*args, **kwargs):
            await self.assign(attacker=0)
            return None

        with patch.object(BaseLayout, "find_one", side_effect=assign_during_validation), \
                patch("elo_bot.extensions.match.bases.find_match_thread_announcement", return_value=None):
            await self.cog.match_base_submit.callback.func(self.cog, ctx, link)
        saved = await Match.get(self.match.id)
        self.assertEqual(saved.participants[1].bases[0].link, layout.link)
        self.assertIn("not saved", ctx.send.await_args.args[0])
        self.assertEqual((await HelperBasePool.get("Barbarian Camp:Good")).picks, 1)

    async def test_view_checks_role_on_the_click_even_if_cached_member_still_has_staff(self):
        layout = await self.layout(0, "assigned")
        receipt = (await self.assign(attacker=0)).kwargs
        click = self.context(9, receipt["components"][0].components[0].custom_id)
        click.payload_role_ids = frozenset()
        await self.cog.assigned_bases_button.callback.func(self.cog, click)
        self.assertNotIn("embeds", click.send.await_args.kwargs)
        self.assertEqual((await BaseLayout.get(layout.id)).normal_helper_handoffs, {})

    async def test_participant_who_also_hosts_cannot_see_assigned_helper_links(self):
        layout = await self.layout(0, "assigned")
        await self.assign(attacker=0)
        await self.match.set({"hosts": ["2", None]})
        ctx = self.context(2)
        await self.cog.match_base_view.callback.func(self.cog, ctx, player=1)
        first = ctx.send.await_args.kwargs["embeds"][0]
        self.assertNotIn(layout.link, first.description)
        self.assertNotEqual(first.image.url, layout.image_url)
        self.assertEqual((await BaseLayout.get(layout.id)).normal_helper_handoffs, {})
