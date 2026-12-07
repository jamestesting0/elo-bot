import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.extensions.leaderboard import LeaderboardCommands, sort_players
from elo_bot.config.presentation import LB_ENTRIES_PER_PAGE
from elo_bot.db.player_models import MatchDistrictStats


def make_player(user_id, attacks, played_at=150):
    matches = []
    for index, (quality, stars, destruction) in enumerate(attacks):
        district = "Capital Peak" if index % 2 == 0 else "Wizard Valley"
        stats = MatchDistrictStats(stars=stars, destruction=destruction, **(
            {} if quality == "legacy" else {"base_quality": quality}
        ))
        matches.append(SimpleNamespace(
            time=played_at,
            players={user_id: SimpleNamespace(
                won=True, stars=stars * 3, destruction=destruction * 3, districts={district: stats}
            )},
        ))
    return SimpleNamespace(user_id=user_id, matches=matches, elo=1500, highest_elo=1500)


def context():
    ctx = MagicMock()
    ctx.author.id = "owner"
    ctx.message.interaction.user.id = "owner"
    ctx.guild.fetch_member = AsyncMock(return_value=None)
    ctx.defer = AsyncMock()
    ctx.send = AsyncMock()
    ctx.edit = AsyncMock()
    ctx.edit_origin = AsyncMock()
    return ctx


class TestLeaderboardTiers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cog = LeaderboardCommands(MagicMock())
        self.cog._seasons_cache = [SimpleNamespace(season_number=1, start=100, end=200)]
        clock = self.enterContext(patch("elo_bot.features.seasons.selection.datetime"))
        clock.now.return_value.timestamp.return_value = 1000

    async def test_hitrate_boards_rank_average_stars_before_destruction(self):
        # Given: in every district and on Good bases, "starry" averages 1.53⭐ 55% and "precise" 1.50⭐ 90%.
        # Each attack is doubled so that both districts get the same attacks.
        def doubled(attacks):
            return [attack for attack in attacks for _ in range(2)]

        precise = make_player("precise", doubled([("Good", 2, 90), ("Good", 1, 90)] * 3))
        starry = make_player("starry", doubled([("Good", 2, 55)] * 53 + [("Good", 1, 55)] * 47))
        self.cog._player_cache = [precise, starry]
        await self.cog._warm_rankings()

        for lb_type in ("Hitrate", "Capital Peak Hitrate"):
            for tier in ("Overall", "Good"):
                with self.subTest(lb_type=lb_type, tier=tier):
                    # When: the board is read from the warmed cache and ranked without it.
                    cached, _, _ = await self.cog._board_rows(
                        lb_type, "1", 100, 200, 0, self.cog._seasons_cache, tier,
                    )
                    scoped = lb_type if tier == "Overall" else f"{lb_type}|{tier}"
                    uncached = await sort_players([precise, starry], scoped, 100, 200)

                    # Then: more average stars ranks first, whatever the destruction.
                    self.assertEqual([player.user_id for player in cached], ["starry", "precise"])
                    self.assertEqual([player.user_id for player in uncached], ["starry", "precise"])

    async def test_mixed_qualities_threshold_ranking_and_season_match_uncached(self):
        strong = make_player("strong", [("Good", 3, 80)] * 5 + [(None, 3, 100)])
        weak = make_player("weak", [("Good", 2, 100)] * 5 + [("Excellent", 3, 100)])
        short = make_player("short", [("Good", 3, 100)] * 4 + [("legacy", 3, 100)])
        old = make_player("old", [("Good", 3, 100)] * 5, played_at=50)
        self.cog._player_cache = [weak, short, strong, old]
        await self.cog._warm_rankings()

        for season, start, end, expected in (
            ("1", 100, 200, ["strong", "weak"]),
            ("All Seasons", -1, 1000, ["old", "strong", "weak"]),
        ):
            with self.subTest(season=season):
                rows, size, _ = await self.cog._board_rows(
                    "Hitrate", season, start, end, 0, self.cog._seasons_cache, "Good"
                )
                self.assertEqual([p.user_id for p in rows], expected)
                self.assertEqual(size, len(expected))
                uncached = await sort_players(list(self.cog._player_cache), "Hitrate|Good", start, end)
                self.assertEqual([p.user_id for p in uncached], expected)

        overall, _, _ = await self.cog._board_rows(
            "Hitrate", "1", 100, 200, 0, self.cog._seasons_cache
        )
        self.assertEqual({p.user_id for p in overall}, {"strong", "weak", "short"})
        district, _, _ = await self.cog._board_rows(
            "Capital Peak Hitrate", "1", 100, 200, 0, self.cog._seasons_cache, "Good"
        )
        self.assertEqual(district, [])

    async def test_each_district_entry_counts_toward_its_quality(self):
        player = make_player("multi", [("Good", 3, 90)] * 2)
        for match in player.matches:
            match.players["multi"].districts["extra"] = SimpleNamespace(
                base_quality="Good", stars=2, destruction=60
            )
        player.matches[0].players["multi"].districts["third"] = SimpleNamespace(
            base_quality="Good", stars=1, destruction=30
        )
        self.cog._player_cache = [player]
        ctx = context()
        await self.cog.leaderboard.callback.func(self.cog, ctx, lb_type="Hitrate", season="1")
        payload = ctx.send.await_args.kwargs
        ctx.message.embeds = [payload["embed"]]
        ctx.message.components = payload["components"]
        ctx.values = ["Good"]
        await self.cog.lb_tier_select.callback.func(self.cog, ctx)
        self.assertIn("`5`", ctx.message.embeds[0].description)
        self.assertIn("/multi?tab=wishlist>", ctx.message.embeds[0].description)
        rows, size, _ = await self.cog._board_rows("Hitrate", "1", 100, 200, 0, self.cog._seasons_cache, "Good")
        self.assertEqual([row.user_id for row in rows], ["multi"])
        self.assertEqual(size, 1)

    async def test_every_quality_filters_district_attacks_independently(self):
        qualities = ("Average", "Good", "Great", "Excellent")
        self.cog._player_cache = []
        for quality in qualities:
            player = make_player(quality, [(quality, 2, 70)] * 5)
            for match in player.matches:
                stats = next(iter(match.players[quality].districts.values()))
                match.players[quality].districts = {"Capital Peak": stats}
            self.cog._player_cache.append(player)
        await self.cog._warm_rankings()
        for quality in qualities:
            with self.subTest(quality=quality):
                rows, _, _ = await self.cog._board_rows(
                    "Capital Peak Hitrate", "1", 100, 200, 0, self.cog._seasons_cache, quality
                )
                self.assertEqual([row.user_id for row in rows], [quality])

    async def test_live_hitrate_keeps_selected_tier_after_refresh(self):
        self.cog._player_cache = [make_player("player", [("Good", 3, 90)] * 5)]
        ctx = context()
        ctx.message.edit = AsyncMock()
        await self.cog.leaderboard.callback.func(self.cog, ctx, lb_type="Hitrate", season="1", live=True)
        payload = ctx.send.await_args.kwargs
        self.assert_live_controls(payload["components"], "Overall")
        ctx.message.embeds = [payload["embed"]]
        ctx.message.components = payload["components"]
        ctx.values = ["Good"]
        await self.cog.lb_tier_select.callback.func(self.cog, ctx)
        ctx.message.components = ctx.edit_origin.await_args.kwargs["components"]
        self.assert_live_controls(ctx.message.components, "Good")

        await self.cog.lb_refresh.callback.func(self.cog, ctx)

        refreshed = ctx.message.edit.await_args.kwargs
        self.assertIn("`5`", refreshed["embeds"][0].description)
        self.assert_live_controls(refreshed.get("components", ctx.message.components), "Good")

    async def test_legacy_live_hitrate_controls_are_updated_on_interaction(self):
        self.cog._player_cache = [make_player("player", [("Good", 3, 90)] * 5)]
        for action in ("select", "refresh"):
            with self.subTest(action=action):
                ctx = context()
                ctx.message.edit = AsyncMock()
                ctx.message.embeds = [ipy.Embed(
                    title="**Hitrate Leaderboard**", fields=[ipy.EmbedField(name="Scope", value="Season 1")],
                )]
                ctx.message.components = [
                    ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Refresh", emoji="🔄",
                                             custom_id="lb_refresh|Good")),
                    ipy.ActionRow(ipy.StringSelectMenu(
                        ipy.StringSelectOption(label="Overall", value="Overall"),
                        ipy.StringSelectOption(label="Good", value="Good", default=True),
                        custom_id="lb_tier_select",
                    )),
                ]

                if action == "select":
                    ctx.values = ["Good"]
                    await self.cog.lb_tier_select.callback.func(self.cog, ctx)
                    edited = ctx.edit_origin.await_args.kwargs
                else:
                    await self.cog.lb_refresh.callback.func(self.cog, ctx)
                    edited = ctx.message.edit.await_args.kwargs

                self.assertIn("`5`", edited["embeds"][0].description)
                self.assert_live_controls(edited.get("components", []), "Good")

    def assert_live_controls(self, components: list[ipy.ActionRow], tier: str) -> None:
        rows = ipy.process_components(components)
        self.assertEqual([len(row["components"]) for row in rows], [1, 1])
        menu, refresh = (row["components"][0] for row in rows)
        self.assertEqual(menu["type"], ipy.ComponentType.STRING_SELECT)
        self.assertEqual([option["value"] for option in menu["options"] if option.get("default")], [tier])
        self.assertEqual(refresh["type"], ipy.ComponentType.BUTTON)
        self.assertEqual(refresh["custom_id"], "lb_refresh" if tier == "Overall" else f"lb_refresh|{tier}")
        self.assertIsNone(refresh.get("label"))
        self.assertEqual(refresh["emoji"]["name"], "🔄")

    async def test_tier_selection_updates_live_and_regular_boards_in_place(self):
        for live in (False, True):
            with self.subTest(live=live):
                self.cog._player_cache = [make_player("player", [("Good", 3, 90)] * 5)]
                self.cog._seasons_cache = [SimpleNamespace(season_number=1, start=100, end=200)]
                ctx = context()
                await self.cog.leaderboard.callback.func(self.cog, ctx, lb_type="Hitrate", season="1", live=live)
                payload = ctx.send.await_args.kwargs
                ctx.message.embeds = [payload["embed"]]
                ctx.message.components = payload["components"]
                ctx.send.reset_mock()
                ctx.defer.reset_mock()
                ctx.values = ["Average"]

                await self.cog.lb_tier_select.callback.func(self.cog, ctx)

                ctx.defer.assert_awaited_once_with(edit_origin=True)
                ctx.edit_origin.assert_awaited_once()
                ctx.send.assert_not_awaited()

    async def test_selectors_pagination_and_empty_quality_keep_state(self):
        self.cog._player_cache = [
            make_player(str(index), [("Good", 3, 100 - index)] * 6)
            for index in range(LB_ENTRIES_PER_PAGE + 1)
        ]
        ctx = context()
        await self.cog.leaderboard.callback.func(self.cog, ctx, lb_type="Hitrate", season="1")
        payload = ctx.send.await_args.kwargs
        ctx.message.embeds = [payload["embed"]]
        ctx.message.components = payload["components"]
        menu = ctx.message.components[-2].components[0]
        self.assertEqual([option.value for option in menu.options],
                         ["Overall", "Excellent", "Great", "Good", "Average"])

        ctx.values = ["Good"]
        await self.cog.lb_tier_select.callback.func(self.cog, ctx)
        self.assertIn("`6`", ctx.message.embeds[0].description)
        ctx.custom_id = f"lb_right|{LB_ENTRIES_PER_PAGE}"
        await self.cog.lb_pagination.callback.func(self.cog, ctx)
        self.assertEqual(ctx.message.components[-1].components[1].label, "2/2")
        self.assertIn("/10?tab=wishlist>", ctx.message.embeds[0].description)
        await self.cog.lb_page_modal.callback.func(self.cog, ctx, page="1")
        self.assertIn("/0?tab=wishlist>", ctx.message.embeds[0].description)

        ctx.values = ["All Seasons"]
        await self.cog.lb_season_select.callback.func(self.cog, ctx)
        self.assertEqual(ctx.message.embeds[0].fields[0].value, "All Seasons")
        self.assertEqual([o.value for o in ctx.message.components[-2].components[0].options if o.default], ["Good"])

        ctx.values = ["Winrate"]
        await self.cog.lb_type_select.callback.func(self.cog, ctx)
        ctx.message.components = ctx.edit_origin.await_args.kwargs["components"]
        ctx.values = ["Hitrate"]
        await self.cog.lb_type_select.callback.func(self.cog, ctx)
        ctx.message.components = ctx.edit_origin.await_args.kwargs["components"]
        self.assertEqual([o.value for o in ctx.message.components[-2].components[0].options if o.default], ["Good"])

        ctx.values = ["Excellent"]
        await self.cog.lb_tier_select.callback.func(self.cog, ctx)
        self.assertNotIn("/0?tab=wishlist>", ctx.message.embeds[0].description)
        self.assertTrue(all(button.disabled for button in ctx.message.components[-1].components))
        self.assertEqual([o.value for o in ctx.message.components[-2].components[0].options if o.default],
                         ["Excellent"])
        ctx.values = ["1"]
        await self.cog.lb_season_select.callback.func(self.cog, ctx)
        self.assertEqual(ctx.message.embeds[0].fields[0].value, "Season 1")
        self.assertEqual([o.value for o in ctx.message.components[-2].components[0].options if o.default],
                         ["Excellent"])
        ctx.values = ["Good"]
        await self.cog.lb_tier_select.callback.func(self.cog, ctx)
        self.assertIn("/0?tab=wishlist>", ctx.message.embeds[0].description)
