from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from bson import ObjectId
from interactions.models.discord.message import process_message_payload
from pymongo.errors import PyMongoError

from elo_bot.db import BaseLayout, BaseLink, Match, Participant, Player, RecordedMatch
from elo_bot.db.match_models import HelperBaseAssignment
from elo_bot.db.result_models import MatchResultOperation, ResultBaseRollback
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.layouts import ratings
from elo_bot.features.results.operations import begin_result_operation, complete_result_operation, delete_archived_result
from elo_bot.features.results.recording import record_base_stats, record_match
from tests.integration._final_fixture import FinalMongoCase


class TestBaseElo(FinalMongoCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        bot = MagicMock(spec=ipy.Client, ext={})
        bot.user.id = 42
        bot.fetch_user = AsyncMock(side_effect=lambda uid: SimpleNamespace(id=uid, display_name=f"B{uid}"))
        self.cog = BaseCommands(bot)
        self.now = int(time())

    async def layout(self, number, stars=2, quality="Excellent", users=6):
        return await BaseLayout(
            id=ObjectId((self.now - 2000).to_bytes(4, "big") + number.to_bytes(8, "big")),
            district="Dragon Cliffs", quality=quality, builder_id=str(number + 100),
            link=f"https://example.test/{number}", image_url=f"https://example.test/{number}.png",
            expiration_date=self.now + 3600, records=[[str(i), stars, 100 if stars == 3 else 62] for i in range(users)],
        ).insert()

    def context(self, kind=ipy.SlashContext, payload=None):
        ctx = MagicMock(spec=kind, defer=AsyncMock(), send=AsyncMock(), edit=AsyncMock(), edit_origin=AsyncMock())
        ctx.author.id = 11
        ctx.author.has_any_role.return_value = True
        ctx.guild.fetch_member = self.cog.bot.fetch_user
        if payload:
            ctx.message.interaction = None
            ctx.message.interaction_metadata = SimpleNamespace(user=SimpleNamespace(id=11))
            serialized = process_message_payload(components=payload["components"])
            ctx.message.components = [ipy.BaseComponent.from_dict_factory(row) for row in serialized["components"]]
            ctx.message.embeds = payload.get("embeds", [payload.get("embed")])
        return ctx

    async def board(self, metric="Elo", quality="Excellent"):
        ctx = self.context()
        await self.cog.base_leaderboard.callback.func(self.cog, ctx, "Dragon Cliffs", quality, hidden=True, metric=metric)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        return ctx.send.await_args.kwargs

    def view_text(self, ctx):
        return "\n".join(
            part.content for part in ctx.send.await_args.kwargs["components"][0].components
            if isinstance(part, ipy.TextDisplayComponent)
        )

    async def test_admission_freezes_peer_estimate_and_moves_never_reseed(self):
        strong = await self.layout(1, stars=1)
        weak = await self.layout(2, stars=3, quality="Good")
        link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        self.cog.bot.owner.send = AsyncMock(return_value=MagicMock(attachments=[MagicMock(url="https://img")]))
        with patch("elo_bot.extensions.base.manage.download_base_screenshot", return_value=True), \
                patch("elo_bot.extensions.base.manage.delete_file"), patch("elo_bot.extensions.base.manage.ipy.File"):
            await self.cog.base_add.callback.func(self.cog, self.context(), link, MagicMock(), "Excellent")
        base = await BaseLayout.find_one(BaseLayout.link == link)
        ctx = self.context()
        await self.cog.base_view.callback.func(self.cog, ctx, base=link)
        self.assertIn("Elo: `1581` (provisional)", self.view_text(ctx))
        self.assertEqual(base.elo_seed.quality, "Excellent")
        self.assertAlmostEqual(base.elo_seed.rating, 1000 + 400 * 0.90072 * 6 / 11)
        await weak.set({"records": strong.records})
        await base.set({"records": strong.records})
        snapshot = await self.cog._base_ratings.load()
        self.assertEqual(snapshot.ratings[base.id].elo, 1332)
        self.assertEqual((await self.cog._base_ratings.seed("Excellent")).rating, 1000)
        await self.cog.base_edit.callback.func(self.cog, self.context(), link, quality="Good")
        self.assertEqual((await BaseLayout.get(base.id)).elo_seed, base.elo_seed)
        self.assertEqual((await self.cog._base_ratings.load()).ratings[base.id].elo, 1332)

    async def test_previous_seed_uses_the_same_display_scale_before_and_after_first_defense(self):
        base = await self.layout(1, users=0, quality="Great")
        await base.set({"elo_seed": {"quality": "Good", "rating": 961, "version": 1}})
        for records, display in [([], 1044), ([["1", 2, 70]], 1051)]:
            await base.set({"records": records})
            ctx = self.context()
            await self.cog.base_view.callback.func(self.cog, ctx, base=base.link)
            performance = self.view_text(ctx)
            self.assertIn(f"Elo: `{display}` (provisional)", performance)
            self.assertEqual((await self.cog._base_ratings.load()).ratings[base.id].elo, display)

    async def test_both_boards_link_missing_builders_and_keep_unresolved_profiles(self):
        unknown = await self.layout(1, stars=1)
        await unknown.set({"builder_id": None})
        await self.layout(2, stars=3)
        self.cog.bot.fetch_user = AsyncMock(return_value=None)
        for metric in ("Hitrate", "Elo"):
            with self.subTest(metric=metric):
                first, second = (await self.board(metric))["embed"].description.strip().splitlines()
                self.assertIn("**[❓Unknown Builder](<https://google.com>)** `6` →", first)
                self.assertIn("**[❓Unknown Builder](<https://discordapp.com/users/102>)** `6` →", second)

    async def test_one_fit_across_qualities_shared_by_view_and_leaderboard(self):
        strong = await self.layout(1, stars=1)
        weak = await self.layout(2, stars=3, quality="Good")
        await self.layout(3, stars=3, quality="Private")
        with patch.object(ratings, "_calculate", wraps=ratings._calculate) as fit:
            first = await self.board()
            self.assertEqual(first["embed"].description.strip(),
                             "🥇 **[B101](<https://discordapp.com/users/101>)** `6` → `1581`")
            self.assertNotIn(str(strong.id), first["embed"].description)
            self.assertNotIn(weak.link, first["embed"].description)
            other = await self.board(quality="Good")
            self.assertIn("`6` → `888`", other["embed"].description)
            ctx = self.context()
            await self.cog.base_view.callback.func(self.cog, ctx, base=strong.link)
            self.assertIn("Elo: `1581`", self.view_text(ctx))
            self.assertEqual(fit.call_count, 1)
            await weak.set({"records": strong.records})
            self.assertIn("`6` → `1125`", (await self.board())["embed"].description)
            self.assertEqual(fit.call_count, 2)

    async def test_view_refreshes_after_a_peer_defense_changes(self):
        strong = await self.layout(1, stars=1)
        weak = await self.layout(2, stars=3, quality="Good")
        with patch.object(ratings, "_inputs", wraps=ratings._inputs) as reads:
            for base, elo in ((strong, 1581), (weak, 888)):
                ctx = self.context()
                await self.cog.base_view.callback.func(self.cog, ctx, base=base.link)
                self.assertIn(f"Elo: `{elo}`", self.view_text(ctx))
            self.assertEqual(reads.await_count, 1)
            await weak.set({"records": strong.records})
            ctx = self.context()
            await self.cog.base_view.callback.func(self.cog, ctx, base=strong.link)
            self.assertIn("Elo: `1125`", self.view_text(ctx))
            self.assertEqual(reads.await_count, 2)

    async def test_readding_an_existing_link_advances_only_real_moves_and_rejects_stale_edits(self):
        base = await self.layout(1, quality="Good")
        link = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"
        await base.set({"link": link, "district": "Barbarian Camp"})
        self.cog.bot.owner.send = AsyncMock(return_value=MagicMock(attachments=[MagicMock(url="https://img")]))
        with patch("elo_bot.extensions.base.manage.download_base_screenshot", return_value=True), \
                patch("elo_bot.extensions.base.manage.delete_file"), patch("elo_bot.extensions.base.manage.ipy.File"):
            for quality in ("Great", "Great", "Good"):
                await self.cog.base_add.callback.func(self.cog, self.context(), link, MagicMock(), quality)
        ctx = self.context()
        with patch("elo_bot.extensions.base.manage.find_base", return_value=base):
            await self.cog.base_edit.callback.func(self.cog, ctx, link, quality="Excellent")
        self.assertIn("Nothing was changed", ctx.send.await_args.args[0])
        saved = await BaseLayout.get(base.id)
        self.assertEqual([change.quality for change in saved.tier_history], ["Great", "Good"])
        self.assertEqual((saved.quality, saved.image_revision, saved.records), ("Good", 3, base.records))
        self.assertIsNone(saved.elo_seed)

    async def test_repeated_hits_stay_provisional_and_hitrate_stays_available(self):
        base = await self.layout(1, users=1)
        await base.set({"records": base.records * 9})
        board = await self.board()
        self.assertIn("6 distinct attackers", board["embed"].description)
        self.assertTrue(all(b.disabled for b in board["components"][-1].components))
        ctx = self.context()
        await self.cog.base_view.callback.func(self.cog, ctx, base=base.link)
        self.assertIn("Elo: `1125` (provisional)", self.view_text(ctx))
        click = self.context(ipy.ComponentContext, board)
        click.values = ["Hitrate"]
        await self.cog.base_lb_metric.callback.func(self.cog, click)
        updated = click.edit_origin.await_args.kwargs
        self.assertIn("`9` → `2.00⭐ 62.00%`", updated["embeds"][0].description)
        self.assertFalse(updated["components"][-1].components[1].disabled)

    async def test_elo_controls_keep_metric_and_recheck_ownership(self):
        for i in range(11):
            await self.layout(i, users=7 if i == 10 else 6)
        board = await self.board()
        self.assertIn("B110", board["embed"].description.splitlines()[0])
        self.assertIn("B100", board["embed"].description.splitlines()[1])
        click = self.context(ipy.ComponentContext, board)
        click.custom_id = board["components"][-1].components[-1].custom_id
        await self.cog.base_lb_right_button.callback.func(self.cog, click)
        last = click.edit_origin.await_args.kwargs
        self.assertIn("B109", last["embeds"][0].description)
        self.assertEqual(last["components"][-1].components[1].label, "2/2")
        modal = self.context(ipy.ModalContext, last)
        await self.cog.base_lb_page_modal.callback.func(self.cog, modal, page="1")
        self.assertEqual(modal.edit.await_args.args, ("@original",))
        self.assertEqual(modal.edit.await_args.kwargs["embeds"][0].description, board["embed"].description)
        switch = self.context(ipy.ComponentContext, last)
        switch.values = ["Good"]
        await self.cog.base_quality_select.callback.func(self.cog, switch)
        updated = switch.edit_origin.await_args.kwargs
        self.assertIn("(Good) · Elo", updated["embeds"][0].title)
        self.assertEqual(updated["components"][-1].components[1].label, "1/1")
        for owner in (None, SimpleNamespace(user=SimpleNamespace(id=22))):
            stranger = self.context(ipy.ComponentContext, board)
            stranger.message.interaction_metadata = owner
            stranger.values = ["Hitrate"]
            await self.cog.base_lb_metric.callback.func(self.cog, stranger)
            stranger.edit_origin.assert_not_awaited()
            self.assertTrue(stranger.send.await_args.kwargs["ephemeral"])

    async def test_incomplete_correction_keeps_previous_rating_until_commit(self):
        base = await self.layout(1, stars=1)
        await self.layout(2, stars=3)
        old = ["7", 1, 63, self.now - 100, "before:base:0:0"]
        await base.set({"records": [*base.records, old]})
        previous = (await self.board())["embed"].description
        pending = await Match(
            token="pending", matched_time=1, participants=[Participant(user_id="8"), Participant(user_id="7")],
            result_operation=MatchResultOperation(
                key="after", created_at=self.now, response={},
                base_rollbacks=[ResultBaseRollback(base_id=base.id, record=old)],
            ),
        ).insert()
        await base.set({"records": [*base.records[:-1], ["7", 3, 100, self.now - 100, "after:base:0:0"]]})
        self.assertEqual((await self.board())["embed"].description, previous)
        await pending.set({"result_operation.completed": True})
        self.assertNotEqual((await self.board())["embed"].description, previous)

    async def test_failed_refresh_labels_the_last_complete_scores_and_recovers(self):
        strong = await self.layout(1, stars=1)
        await self.layout(2, stars=3)
        first = await self.board()
        await strong.set({"records": []})
        with patch.object(ratings, "_inputs", side_effect=PyMongoError("read interrupted")):
            delayed = await self.board()
            self.assertIn(first["embed"].description, delayed["embed"].description)
            self.assertIn("cached", delayed["embed"].description.lower())
        fresh = await self.board()
        self.assertNotIn("B101", fresh["embed"].description)
        self.assertNotIn("cached", fresh["embed"].description.lower())

    async def test_invalid_defense_does_not_count_as_a_sixth_attacker(self):
        base = await self.layout(1, users=5)
        await base.set({"records": [*base.records, ["six", 0, 0]]})
        self.assertIn("6 distinct attackers", (await self.board())["embed"].description)

    async def test_ranked_result_keeps_assignment_across_renewal_and_archived_deletion(self):
        base = await self.layout(1, users=5)
        for user in ("11", "22"):
            await Player(id=user, user_id=user, tag=f"#P{user}", elo=1300, highest_elo=1400).insert()
        match = await Match(
            token="match", matched_time=self.now - 200, final_districts=["Dragon Cliffs", "Goblin Mines", "Golem Quarry"],
            participants=[
                Participant(user_id="11", matched_elo=1120, highest_elo_at_match=1260),
                Participant(user_id="22", matched_elo=1050, highest_elo_at_match=1130,
                            bases=[BaseLink(link="original", image="img", base_quality="Excellent"), None, None]),
            ],
            normal_helper_assignments={
                "1:0": HelperBaseAssignment(layout_id=base.id, link="original", assigned_at=self.now - 150,
                                             tier_revision=1),
            },
        ).insert()
        response = {"player1": "3.100\n2.80\n1.70", "player2": "1.65\n2.75\n2.88"}
        await begin_result_operation(match, response)
        await record_base_stats({"11": response["player1"].splitlines()}, match)
        self.assertIn("6 distinct attackers", (await self.board())["embed"].description)
        guild = MagicMock(fetch_member=AsyncMock(return_value=MagicMock(display_name="P", send=AsyncMock())))
        bot = MagicMock(get_ext=MagicMock(return_value=None))
        with patch("elo_bot.features.results.recording.fetch_user_match_id_choices", new=AsyncMock()):
            await record_match(guild, bot, "11", "22", response, match.final_districts, match.token)
        match = await Match.get(match.id)
        await complete_result_operation(match)
        record = await RecordedMatch.get(match.recorded_match_id)
        attacker = record.players["11"]
        self.assertEqual((attacker.matched_elo, attacker.highest_elo_at_match), (1120, 1260))
        defense = attacker.districts["Dragon Cliffs"]
        self.assertEqual((defense.layout_id, defense.base_quality, defense.tier_revision), (base.id, "Excellent", 1))
        self.assertIsNone(record.players["22"].districts["Dragon Cliffs"].layout_id)
        self.assertEqual((await BaseLayout.get(base.id)).records[-1],
                         ["11", 3, 100, defense.defended_at, defense.defense_key])
        self.assertIn("`6` → `1125`", (await self.board())["embed"].description)
        await match.delete()
        self.assertTrue(await delete_archived_result(record))
        self.assertIsNone(await RecordedMatch.get(record.id))
        self.assertEqual((await BaseLayout.get(base.id)).records, base.records)
        self.assertIn("6 distinct attackers", (await self.board())["embed"].description)
