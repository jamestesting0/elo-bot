import asyncio
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from bson import ObjectId
from interactions.models.discord.message import process_message_payload
from pymongo.errors import PyMongoError

from elo_bot.core.base_review import Proposal, Review, ReviewLayout
from elo_bot.db import BaseLayout, BaseLink, Match, Participant, RecordedMatch, Season
from elo_bot.db.player_models import HelperBasePool
from elo_bot.db.result_models import MatchResultOperation
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.layouts.review import load_review
from elo_bot.features.matches.attack_bases import choose_bases
from tests._contexts import private_reply, private_reply_context
from tests.integration._final_fixture import FinalMongoCase


def card_text(payload):
    return "\n".join(part.content for part in payload["components"][0].components
                     if isinstance(part, ipy.TextDisplayComponent))


def menu(payload):
    return next(part.components[0] for part in payload["components"][0].components
                if isinstance(part, ipy.ActionRow) and isinstance(part.components[0], ipy.StringSelectMenu))


def button(payload, label):
    card, *rows = payload["components"]
    return next(control for part in (*card.components, *rows) if isinstance(part, ipy.ActionRow)
                for control in part.components if isinstance(control, ipy.Button) and control.label == label)


class TestBaseTools(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.bot = MagicMock(spec=ipy.Client, ext={}, builder_names={})
        self.bot.owner = MagicMock(id=42)
        self.bot.user = MagicMock(id=90)
        self.cog = BaseCommands(self.bot)
        self.now = int(time())

    def context(self, kind=ipy.SlashContext, *, manager=True, user=11):
        ctx = MagicMock(spec=kind, defer=AsyncMock(), send=AsyncMock(), edit_origin=AsyncMock())
        ctx.author.id = user
        ctx.author.has_any_role.return_value = manager
        ctx.author.has_role.return_value = manager
        ctx.guild.fetch_member = AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid, display_name=f"B{uid}"))
        return ctx

    async def add(self, i, quality="Good", builder="11", stars=None):
        oid = ObjectId((self.now - 2000).to_bytes(4, "big") + i.to_bytes(8, "big"))
        records = []
        if stars is not None:
            for player in range(8):
                at = self.now - 1450 + i * 125 + player
                records.append([str(player + 1), stars, 100 if stars == 3 else 70, at])
                await RecordedMatch.get_pymongo_collection().insert_one({
                    "_id": str(at), "time": at, "players": {str(player + 1): {"districts": {
                        "Dragon Cliffs": {"stars": stars, "destruction": records[-1][2], "base_quality": quality},
                    }}},
                })
        return await BaseLayout(id=oid, district="Dragon Cliffs", quality=quality, records=records,
                                link=f"https://example.test/{i}", image_url=f"https://example.test/{i}.png",
                                expiration_date=self.now + 3600, builder_id=builder).insert()

    async def test_direct_jump_keeps_sort_and_honors_scope_for_pasted_links_and_ids(self):
        first = await self.add(1)
        second = await self.add(2)
        foreign = await self.add(3, builder="22")
        private = await self.add(4, quality="Private")
        for value, sort in [(first.link, "newest"), (str(second.id), "best")]:
            ctx = self.context(manager=False)
            await self.cog.base_view.callback.func(self.cog, ctx, base=value, sort=sort)
            kwargs = ctx.send.await_args.kwargs
            self.assertIn(first.link if sort == "newest" else second.link, kwargs["embed"].description)
            self.assertEqual(kwargs["components"][-1].components[1].label, "2/2")
            self.assertTrue(kwargs["ephemeral"])
        for value, manager in [(foreign.link, False), (str(foreign.id), False), (private.link, True)]:
            ctx = self.context(manager=manager)
            await self.cog.base_view.callback.func(self.cog, ctx, base=value)
            self.assertNotIn("embed", ctx.send.await_args.kwargs)
            self.assertNotIn(value, ctx.send.await_args.args[0])

    async def test_manager_playing_cannot_open_an_assigned_layout_even_after_renewal(self):
        base = await self.add(1, builder="22")
        other = await self.add(2, builder="22")
        await self.add(3, quality="Private")
        await base.set({"previous_links": ["old-link"]})
        match = await Match(token="match", matched_time=1, participants=[
            Participant(user_id="11"),
            Participant(user_id="22", bases=[BaseLink(link="old-link", image="image"), None, None]),
        ]).insert()
        ctx = self.context(ipy.AutocompleteContext)
        ctx.kwargs = {}
        ctx.input_text = ""
        await self.cog.base_view_autocomplete(ctx)
        self.assertEqual([choice["value"] for choice in ctx.send.await_args.args[0]], [str(other.id)])
        await self.cog.base_view.callback.func(self.cog, ctx := self.context(), base=str(base.id))
        self.assertNotIn("embed", ctx.send.await_args.kwargs)
        await match.delete()
        await self.cog.base_view.callback.func(self.cog, ctx := self.context(), base=str(base.id))
        self.assertIn(base.link, ctx.send.await_args.kwargs["embed"].description)

    async def open_category(self, payload, value, user=11):
        click = self.context(ipy.ComponentContext, user=user)
        click.custom_id = menu(payload).custom_id
        click.values = [value]
        await self.cog.tier_review_category.callback.func(self.cog, click)
        return click.edit_origin.await_args.kwargs

    async def approval_catalog(self, *, outliers=1, good=6):
        bases = []
        for i in range(good + 6):
            base = await self.add(i, "Good" if i < good else "Great")
            stars = 1 if i < outliers else 3 if i < good else 2
            await base.set({"records": [[str(u), stars, 100 if stars == 3 else 70] for u in range(8)]})
            bases.append(base)
        return bases

    async def approval_card(self, category="1", user=11):
        ctx = self.context(user=user)
        await self.cog.base_review.callback.func(self.cog, ctx, direction="Promotions")
        return await self.open_category(ctx.send.await_args.kwargs, category, user)

    def approval_click(self, detail, user=11):
        ctx = private_reply_context(self.context(ipy.ComponentContext, user=user))
        ctx.custom_id = button(detail, "Approve").custom_id
        return ctx

    async def test_approval_cannot_chain_a_second_promotion_on_the_same_history(self):
        bases = await self.approval_catalog()
        for i in range(12, 18):
            base = await self.add(i, "Excellent")
            await base.set({"records": [[str(u), 2, 60] for u in range(8)]})
        click = self.approval_click(await self.approval_card())
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        moved = await BaseLayout.get(bases[0].id)
        self.assertEqual((moved.quality, moved.records), ("Great", bases[0].records))
        report = await load_review(None, None, "Great", None)
        self.assertNotIn(str(moved.id), [p.layout.id for p in report.proposals])
        self.assertEqual(report.historical, 6)

    async def test_return_to_original_tier_needs_eight_attackers_from_this_placement(self):
        base = await self.add(0, stars=3)
        for i in range(1, 12):
            await self.add(i, "Good" if i < 6 else "Great", stars=3 if i < 6 else 2)
        with patch("elo_bot.features.bases.layouts.placement.time", return_value=self.now - 30):
            for tier in ("Great", "Good", "Good"):
                await self.cog.base_edit.callback.func(self.cog, self.context(), str(base.id), quality=tier)
        report = await load_review(None, None, "Good", None)
        self.assertEqual((report.eligible, report.historical, report.proposals), (5, 0, ()))
        saved = await BaseLayout.get(base.id)
        self.assertEqual([change.quality for change in saved.tier_history], ["Great", "Good"])

        async def hit(user, revision, quality):
            key = f"{user}-{revision}-{quality}"
            at = self.now - 10
            score = {"stars": 1, "destruction": 70, "layout_id": base.id, "defense_key": key,
                     "defended_at": at, "base_quality": quality, "tier_revision": revision}
            await RecordedMatch.get_pymongo_collection().insert_one({
                "_id": key, "time": at, "players": {user: {"districts": {base.district: score}}},
            })
            await BaseLayout.get_pymongo_collection().update_one(
                {"_id": base.id}, {"$push": {"records": [user, 1, 70, at, key]}})

        for u in range(7):
            await hit(str(u), 2, "Good")
        await hit("late", 0, "Good")
        await hit("other", 1, "Great")
        await hit("wrong", 2, "Great")
        await BaseLayout.get_pymongo_collection().update_one(
            {"_id": base.id}, {"$push": {"records": ["unlinked", 1, 70, self.now - 10, "0-2-Good"]}})
        report = await load_review(None, None, "Good", None)
        self.assertEqual((report.eligible, report.historical, report.proposals), (5, 0, ()))
        await hit("7", 2, "Good")
        report = await load_review(None, None, "Good", None)
        row, = report.proposals
        self.assertEqual((row.layout.id, row.attackers, row.target), (str(base.id), 8, "Great"))
        self.assertEqual(len(row.layout.defenses), 8)
        with patch("elo_bot.features.bases.layouts.review.time", return_value=self.now + 3 * 86400):
            await BaseLayout.get_pymongo_collection().update_many({}, {"$set": {"expiration_date": self.now + 4 * 86400}})
            older = await load_review(None, None, "Good", None)
            self.assertEqual((older.eligible, older.historical), (0, 6))
            historical, = older.proposals
            self.assertEqual((historical.attackers, historical.raw, historical.category), (8, 1, "Worth Reviewing"))

    async def test_one_click_moves_only_the_shown_base_and_retires_its_button(self):
        bases = await self.approval_catalog(outliers=2, good=10)
        detail = await self.approval_card()
        parts = detail["components"][0].components
        image = next(i for i, part in enumerate(parts) if isinstance(part, ipy.MediaGalleryComponent))
        self.assertEqual([b.label for b in parts[image + 1].components], ["Approve", "Defenses"])
        self.assertIn(bases[0].link, card_text(detail))
        self.assertIn("🎖️ **Good** (10) → 🏅 **Great** (6)", card_text(detail))
        click = self.approval_click(detail)
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        result = click.edit_origin.await_args.kwargs
        self.assertIn("approved", card_text(result))
        self.assertIn(bases[1].link, card_text(result))
        self.assertIn("🎖️ **Good** (9) → 🏅 **Great** (7)", card_text(result))
        self.assertEqual(result["components"][1].components[1].label, "1/1")
        self.assertFalse(button(result, "1/1").disabled)
        self.assertEqual([o.label for o in menu(result).options if o.default], ["Worth Reviewing (1)"])
        replay = self.approval_click(detail)
        await self.cog.tier_review_approve.callback.func(self.cog, replay)
        replay.edit_origin.assert_not_awaited()
        saved = await BaseLayout.get(bases[0].id)
        self.assertEqual(saved.quality, "Great")
        self.assertEqual(saved.records, bases[0].records)
        self.assertEqual(len(saved.operation_receipts), 1)
        self.assertIn(":11:Good:Great", saved.operation_receipts[0])
        self.assertEqual((await BaseLayout.get(bases[1].id)).quality, "Good")
        for tier in ("Good", "Great"):
            pool = await HelperBasePool.get(f"Dragon Cliffs:{tier}")
            self.assertEqual((pool.picks, pool.review_revision), (0, 1))

    async def test_view_toggle_does_not_follow_the_index_after_another_manager_approves(self):
        bases = await self.approval_catalog()
        view = self.context(user=55)
        await self.cog.base_view.callback.func(self.cog, view, quality="Good", base=bases[0].link)
        original = view.send.await_args.kwargs
        self.assertIn(bases[0].link, original["embed"].description)
        click = self.approval_click(await self.approval_card())
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Great")
        toggle = private_reply_context(self.context(ipy.ComponentContext, user=55))
        toggle.message.interaction.user = 55
        toggle.message.components = original["components"]
        toggle.message.embeds = [original["embed"]]
        toggle.custom_id = original["components"][1].components[0].custom_id
        toggle.values = ["Defense Log"]
        await self.cog.base_list_embed_type_select.callback.func(self.cog, toggle)
        toggle.edit_origin.assert_not_awaited()
        self.assertIn("no longer on this page", private_reply(toggle))

    async def test_approval_rechecks_an_open_slot_and_preserves_a_drawn_base(self):
        bases = await self.approval_catalog()
        await bases[0].set({"builder_id": "99"})
        detail = await self.approval_card(user=55)
        match = await Match(
            token="partial", matched_time=1, primary_base_quality="Great", secondary_base_quality="Good",
            final_districts=["Dragon Cliffs", "Balloon Lagoon", "Barbarian Camp"],
            participants=[Participant(user_id="11"), Participant(user_id="22", secondary_base_index=0,
                          bases=[None, BaseLink(link="saved", image="image", base_quality="Great"), None])],
        ).insert()
        click = self.approval_click(detail, user=55)
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Good")
        click.edit_origin.assert_not_awaited()
        self.assertIn("no longer available", private_reply(click))
        blocked = await self.approval_card("2", user=55)
        self.assertIn("ongoing match", card_text(blocked))
        self.assertNotIn("tier_approve", str(blocked["components"][0].to_dict()))
        drawn = await choose_bases(match.token, SimpleNamespace(id=11), SimpleNamespace(id=22), True)
        self.assertEqual(drawn.participants[1].bases[0].link, bases[0].link)
        retry = self.approval_click(await self.approval_card(user=55), user=55)
        await self.cog.tier_review_approve.callback.func(self.cog, retry)
        self.assertIn("approved", card_text(retry.edit_origin.await_args.kwargs))
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Great")
        saved = await Match.get(match.id)
        self.assertEqual(saved.participants, drawn.participants)
        self.assertEqual(saved.participants[1].bases[0].base_quality, "Good")

    async def test_recommended_demotion_updates_quality_without_rewriting_defenses(self):
        target = await self.add(0, "Great", stars=3)
        for i in range(1, 12):
            await self.add(i, "Great" if i < 6 else "Good", stars=1 if i < 6 else 2)
        ctx = self.context()
        await self.cog.base_review.callback.func(self.cog, ctx, direction="Demotions")
        detail = await self.open_category(ctx.send.await_args.kwargs, "0")
        self.assertIn("🏅 **Great** (6) → 🎖️ **Good** (6)", card_text(detail))
        self.assertIn("**Stats**\nAttacker-adjusted Hitrate: `2.64⭐`\n"
                      "Hitrate Cutoff: `1.91⭐`\n", card_text(detail))
        click = self.approval_click(detail)
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        saved = await BaseLayout.get(target.id)
        self.assertEqual((saved.quality, saved.records), ("Good", target.records))
        self.assertIn("Great → Good", card_text(click.edit_origin.await_args.kwargs))

    async def test_concurrent_reviews_can_only_commit_one_move_for_the_same_base(self):
        bases = await self.approval_catalog()
        clicks = [self.approval_click(await self.approval_card(user=user), user) for user in (11, 12)]
        async with asyncio.timeout(10):
            await asyncio.gather(*(self.cog.tier_review_approve.callback.func(self.cog, ctx) for ctx in clicks))
        self.assertEqual(sum(ctx.edit_origin.await_count for ctx in clicks), 1)
        winner = next(ctx for ctx in clicks if ctx.edit_origin.await_count)
        self.assertIn("All suggestions reviewed", card_text(winner.edit_origin.await_args.kwargs))
        self.assertEqual(len(winner.edit_origin.await_args.kwargs["components"]), 1)
        saved = await BaseLayout.get(bases[0].id)
        self.assertEqual((saved.quality, len(saved.operation_receipts)), ("Great", 1))

    async def test_two_managers_cannot_both_remove_the_last_available_slot_in_a_pool(self):
        bases = await self.approval_catalog(outliers=2, good=6)
        first = await self.approval_card()
        second = await self.approval_card(user=12)
        next_page = self.context(ipy.ComponentContext, user=12)
        next_page.custom_id = button(second, "▶️").custom_id
        await self.cog.tier_review_page.callback.func(self.cog, next_page)
        clicks = [self.approval_click(first), self.approval_click(next_page.edit_origin.await_args.kwargs, 12)]
        async with asyncio.timeout(10):
            await asyncio.gather(*(self.cog.tier_review_approve.callback.func(self.cog, ctx) for ctx in clicks))
        self.assertEqual(sum(ctx.edit_origin.await_count for ctx in clicks), 1)
        qualities = [(await BaseLayout.get(b.id)).quality for b in bases[:2]]
        self.assertCountEqual(qualities, ["Great", "Good"])
        winner = next(ctx for ctx in clicks if ctx.edit_origin.await_count)
        refreshed = winner.edit_origin.await_args.kwargs
        self.assertEqual([o.label for o in menu(refreshed).options], ["Blocked (1)"])
        self.assertNotIn("tier_approve", str(refreshed["components"][0].to_dict()))

    async def test_archive_has_defenses_but_no_approval(self):
        target = await self.add(0)
        layout = ReviewLayout(str(target.id), target.district, target.quality, (), frozenset())
        row = Proposal(layout, "Great", 9, 1.7, 1.8, 2.2, 0.1, consistent=9)
        with patch("elo_bot.extensions.base.review.load_review", return_value=Review(14, 12, 12, (row,))):
            detail = await self.approval_card("0")
        self.assertIn("Read-only", card_text(detail))
        self.assertNotIn("tier_approve", str(detail["components"][0].to_dict()))
        self.assertFalse(button(detail, "Defenses").disabled)

    async def test_failed_pool_write_rolls_back_approval_and_allows_retry(self):
        bases = await self.approval_catalog()
        detail = await self.approval_card()
        click = self.approval_click(detail)
        with patch.object(HelperBasePool, "get_pymongo_collection") as collection:
            collection.return_value.update_one = AsyncMock(side_effect=PyMongoError("pool unavailable"))
            await self.cog.tier_review_approve.callback.func(self.cog, click)
        self.assertIn("Could not verify", private_reply(click))
        click.edit_origin.assert_not_awaited()
        saved = await BaseLayout.get(bases[0].id)
        self.assertEqual((saved.quality, saved.operation_receipts), ("Good", []))
        self.assertEqual(saved.tier_history, [])
        retry = self.approval_click(detail)
        retry.edit_origin.side_effect = ipy.errors.HTTPException(MagicMock(status=503), {"message": "Unavailable"})
        await self.cog.tier_review_approve.callback.func(self.cog, retry)
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Great")
        self.assertIn("approved", private_reply(retry))

    async def test_rejects_lost_permissions_changed_layout_and_new_match_reservation(self):
        bases = await self.approval_catalog()
        detail = await self.approval_card()
        for manager, user in [(False, 11), (True, 12)]:
            click = self.approval_click(detail)
            click.author.id = user
            click.author.has_any_role.return_value = manager
            await self.cog.tier_review_approve.callback.func(self.cog, click)
            self.assertTrue(click.send.await_args.kwargs["ephemeral"])
            click.edit_origin.assert_not_awaited()
        match = await Match(token="match", matched_time=1, participants=[
            Participant(user_id="11"),
            Participant(user_id="22", bases=[BaseLink(link=bases[0].link, image="image"), None, None]),
        ]).insert()
        reserved = self.approval_click(detail)
        await self.cog.tier_review_approve.callback.func(self.cog, reserved)
        reserved.edit_origin.assert_not_awaited()
        await match.delete()
        await bases[0].set({"image_revision": 1})
        stale = self.approval_click(detail)
        await self.cog.tier_review_approve.callback.func(self.cog, stale)
        stale.edit_origin.assert_not_awaited()
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Good")

    async def test_blocked_move_has_no_approval_and_cannot_be_applied(self):
        bases = await self.approval_catalog(good=3)
        detail = await self.approval_card("2")
        self.assertIn("**Notes**\n- **Blocked**", card_text(detail))
        self.assertIn("would leave 2", card_text(detail))
        self.assertNotIn("tier_approve", str(detail["components"][0].to_dict()))
        click = private_reply_context(self.context(ipy.ComponentContext))
        token = menu(detail).custom_id.split("|")[1]
        click.custom_id = f"tier_approve|{token}|2|0|{bases[0].id}"
        await self.cog.tier_review_approve.callback.func(self.cog, click)
        click.edit_origin.assert_not_awaited()
        self.assertEqual((await BaseLayout.get(bases[0].id)).quality, "Good")

    async def test_pending_eighth_defense_does_not_create_an_approvable_suggestion(self):
        bases = await self.approval_catalog()
        await bases[0].set({"records": [*bases[0].records[:7], ["7", 1, 70, self.now - 10, "new:base:0:0"]]})
        match = await Match(token="pending", matched_time=1, participants=[
            Participant(user_id="8"), Participant(user_id="7"),
        ], result_operation=MatchResultOperation(key="new", created_at=self.now - 10, response={})).insert()
        ctx = self.context()
        await self.cog.base_review.callback.func(self.cog, ctx, direction="Promotions")
        self.assertIn("No tier changes suggested", card_text(ctx.send.await_args.kwargs))
        await match.set({"result_operation.completed": True})
        self.assertIn(bases[0].link, card_text(await self.approval_card()))

    async def test_review_navigation_is_private_and_rechecks_access_and_catalog(self):
        await Season(season_number=1, start=self.now - 3000, end=self.now - 1500).insert()
        target = await self.add(0, stars=1)
        for i in range(1, 12):
            await self.add(i, "Good" if i < 6 else "Great", stars=3 if i < 6 else 2)
        await self.add(12, quality="Private")
        ctx = self.context()
        await self.cog.base_review.callback.func(self.cog, ctx, direction="Promotions")
        summary = ctx.send.await_args.kwargs
        self.assertTrue(summary["ephemeral"])
        self.assertEqual([option.label for option in menu(summary).options], ["Recommended (1)"])
        self.assertIn("**Scope**\nAll Districts\nAll Tiers\nPromotions Only", card_text(summary))
        self.assertIn("**1** promotion", card_text(summary))
        self.assertNotIn("demotion", card_text(summary))
        control = menu(summary).custom_id
        for manager, user in [(False, 11), (True, 12)]:
            click = self.context(ipy.ComponentContext, manager=manager, user=user)
            click.custom_id = control
            click.values = ["0"]
            await self.cog.tier_review_category.callback.func(self.cog, click)
            click.edit_origin.assert_not_awaited()
            self.assertTrue(click.send.await_args.kwargs["ephemeral"])
        click = self.context(ipy.ComponentContext)
        click.custom_id = control
        click.values = ["0"]
        await self.cog.tier_review_category.callback.func(self.cog, click)
        detail = click.edit_origin.await_args.kwargs
        payload = process_message_payload(components=detail["components"])
        self.assertTrue(payload["flags"] & ipy.MessageFlags.IS_COMPONENTS_V2)
        self.assertIn("8/8", card_text(detail))
        self.assertIn("**[B11](<https://discordapp.com/users/11>)**", card_text(detail))
        self.assertIn(target.link, card_text(detail))
        self.assertNotIn(str(target.id), card_text(detail))
        self.assertFalse(button(detail, "1/1").disabled)
        self.assertEqual((await BaseLayout.get(target.id)).quality, "Good")
        log = self.context(ipy.ComponentContext)
        log.custom_id = button(detail, "Defenses").custom_id
        log.message.embeds = []
        await self.cog.tier_review_page.callback.func(self.cog, log)
        self.assertTrue(log.send.await_args.kwargs["ephemeral"])
        self.assertIn("**Defenses**", str(log.send.await_args.kwargs["components"][0].to_dict()))
        await target.set({"quality": "Private"})
        await self.cog.tier_review_category.callback.func(self.cog, click)
        self.assertNotIn(target.link, card_text(click.edit_origin.await_args.kwargs))
        with patch("elo_bot.extensions.base.review.monotonic", return_value=float("inf")):
            await self.cog.tier_review_category.callback.func(self.cog, click)
        self.assertIn("expired", click.send.await_args.args[0])

    async def test_review_jump_uses_current_category_and_rechecks_access(self):
        bases = [await self.add(i) for i in range(27)]
        rows = tuple(Proposal(ReviewLayout(str(b.id), b.district, b.quality, (), frozenset()),
                              "Great", 8, 1.5, 1.7, 2.1, 0.1, consistent=8 if i == 1 else 6)
                     for i, b in enumerate(bases))
        ctx = self.context()
        with patch("elo_bot.extensions.base.review.load_review", return_value=Review(None, 27, 27, rows)):
            await self.cog.base_review.callback.func(self.cog, ctx, district="Dragon Cliffs")
        self.assertEqual(len(ctx.send.await_args.kwargs["components"]), 1)
        detail = await self.open_category(ctx.send.await_args.kwargs, "1")
        card, pager = detail["components"]
        self.assertIsInstance(card, ipy.ContainerComponent)
        self.assertIsInstance(pager, ipy.ActionRow)
        page_button = pager.components[1]
        self.assertEqual(page_button.label, "1/26")
        self.assertFalse(page_button.disabled)
        jump = self.context(ipy.ComponentContext)
        jump.custom_id = page_button.custom_id
        jump.send_modal = AsyncMock()
        await self.cog.tier_review_page.callback.func(self.cog, jump)
        jump.defer.assert_not_awaited()
        modal_id = jump.send_modal.await_args.args[0].custom_id

        for value, expected in [("2", 2), ("26", 26), ("1", 0)]:
            modal = self.context(ipy.ModalContext)
            modal.custom_id = modal_id
            modal.edit = AsyncMock()
            await self.cog.tier_review_modal.callback.func(self.cog, modal, page=value)
            modal.defer.assert_awaited_once_with(edit_origin=True)
            self.assertEqual(modal.edit.await_args.args, ("@original",))
            result = modal.edit.await_args.kwargs
            self.assertIn(bases[expected].link, card_text(result))
            self.assertEqual([o.label for o in menu(result).options if o.default], ["Worth Reviewing (26)"])
            prev, counter, following = result["components"][1].components
            self.assertEqual((prev.disabled, counter.label, following.disabled),
                             (value == "1", f"{value}/26", value == "26"))
        for value, manager, user in [("27", True, 11), ("0", True, 11), ("2", False, 11), ("2", True, 22)]:
            modal = self.context(ipy.ModalContext, manager=manager, user=user)
            modal.custom_id = modal_id
            modal.edit = AsyncMock()
            await self.cog.tier_review_modal.callback.func(self.cog, modal, page=value)
            self.assertTrue(modal.send.await_args.kwargs["ephemeral"])
            modal.edit.assert_not_awaited()
        modal = self.context(ipy.ModalContext)
        modal.custom_id = modal_id
        modal.edit = AsyncMock()
        with patch("elo_bot.extensions.base.review.monotonic", return_value=float("inf")):
            await self.cog.tier_review_modal.callback.func(self.cog, modal, page="2")
        self.assertIn("expired", modal.send.await_args.args[0])
        modal.edit.assert_not_awaited()

    async def test_summary_counts_only_unblocked_moves_and_skips_empty_categories(self):
        layout = ReviewLayout(str(ObjectId()), "Dragon Cliffs", "Good", (), frozenset())
        rows = (Proposal(layout, "Great", 8, 1.5, 1.7, 2.1, 0.1, historical=True),
                Proposal(layout, "Average", 9, 2.8, 2.7, 2.1, 0.2, consistent=6),
                Proposal(layout, "Great", 8, 1.5, 1.7, 2.1, 0.1, blocked="Pool too small."))
        ctx = self.context()
        with patch("elo_bot.extensions.base.review.load_review", return_value=Review(None, 1045, 0, rows, 861)):
            await self.cog.base_review.callback.func(self.cog, ctx)
        summary = ctx.send.await_args.kwargs
        self.assertIn("**Scope**\nAll Districts\nAll Tiers\nAll History", card_text(summary))
        self.assertIn("**Suggested Changes**\n↑ **1** promotion\n↓ **1** demotion", card_text(summary))
        self.assertEqual([option.label for option in menu(summary).options], ["Worth Reviewing (2)", "Blocked (1)"])

    async def test_archived_review_uses_only_results_through_that_season(self):
        await Season(season_number=1, start=self.now - 3000, end=self.now - 1500).insert()
        await self.add(0, stars=1)
        ctx = self.context()
        await self.cog.base_review.callback.func(self.cog, ctx, season=1, district="Dragon Cliffs", quality="Good")
        summary = ctx.send.await_args.kwargs
        self.assertIn("**Scope**\nDragon Cliffs\nGood Tier\nThrough Season 1 · Read-only", card_text(summary))
        self.assertIn("8 distinct attackers", card_text(summary))
        self.assertFalse(any(isinstance(part, ipy.ActionRow) for part in summary["components"][0].components))
        await self.cog.base_review.callback.func(self.cog, ctx, season=2)
        self.assertIn("No tier changes suggested", card_text(ctx.send.await_args.kwargs))
        await self.cog.base_review.callback.func(self.cog, ctx, season=3)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertIn("valid date range", ctx.send.await_args.args[0])

    async def test_synced_catalog_without_match_history_shows_historical_review_only(self):
        await Season(season_number=16, start=self.now - 3000, end=self.now - 500).insert()
        for i in range(12):
            base = await self.add(i, "Good" if i < 6 else "Great", builder=None)
            stars = 1 if i == 0 else 3 if i < 6 else 2
            records = [[str(user), stars, 70] for user in range(4)]
            records.extend([str(user), stars, 70, self.now - 800] for user in range(4, 8))
            await base.set({"records": records})
        ctx = self.context()
        await self.cog.base_review.callback.func(self.cog, ctx)
        summary = ctx.send.await_args.kwargs
        self.assertEqual([option.label for option in menu(summary).options], ["Worth Reviewing (1)"])
        detail = await self.open_category(summary, "1")
        self.assertIn("**Notes**\n- Full history of 8 attackers.\n- No recent verified attacks.", card_text(detail))
        self.assertNotIn("No match records", card_text(detail))
        self.assertIn("Hitrate Cutoff: `2.09⭐`\n", card_text(detail))
        self.assertNotIn("Base Pool Projection", card_text(detail))
        self.assertIn("🎖️ **Good** (6) → 🏅 **Great** (6)", card_text(detail))
        unknown = "**[❓Unknown Builder](<https://google.com>)**"
        self.assertIn(unknown, card_text(detail))
        self.assertNotIn("discordapp.com/users/", card_text(detail))
        view = self.context()
        await self.cog.base_view.callback.func(self.cog, view, quality="Good")
        self.assertEqual(view.send.await_args.kwargs["embed"].fields[0].value, unknown)
        self.assertNotIn("0/8", card_text(detail))
        await self.cog.base_review.callback.func(self.cog, ctx, season=16)
        self.assertFalse(any(isinstance(part, ipy.ActionRow) for part in ctx.send.await_args.kwargs["components"][0].components))
