import unittest
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.ids import GUILD_IDS
from elo_bot.config.presentation import CLAN_LINK_PREFIX, GREEN_COLOR
from elo_bot.db import EloFinal, EloFinalMatch, Match
from elo_bot.extensions.final import FinalCommands, views
from elo_bot.features.finals import bracket_ui
from elo_bot.features.finals.bracket_ui import match_view
from elo_bot.features.finals.labels import match_mode, pairing_activity


def final_match(**fields) -> Match:
    """A Final match as stored: unscheduled matches keep the model's default is_war=True."""
    return Match.model_construct(**{
        "id": PydanticObjectId(), "token": "TOK", "format": "elo_final_seven", "is_war": True,
        "final_superseded": False, "final_result_id": None, "final_started_times": [None, None],
        "times": [None, None], "final_hosting_times": [None, None], "scheduled_times": [None, None],
        "hosts": [None, None], "host_clans": [None, None], **fields,
    })


def live(**fields) -> Match:
    return final_match(**{"is_war": False, "final_started_times": [100, 100], "times": [100, None],
                          "final_hosting_times": [100, None], "hosts": ["9", None], "host_clans": ["#CLAN", None],
                          **fields})


class TestFinalMatchMode(unittest.IsolatedAsyncioTestCase):
    def test_modes_follow_the_current_match_run(self):
        cases = {
            "unscheduled": (final_match(), None),
            "scheduled live": (final_match(is_war=False, scheduled_times=[200, 200], times=[200, 200]), None),
            "playing live": (live(), "live"),
            "aborted live": (live(times=[None, None], final_hosting_times=[None, None], hosts=[None, None],
                                  host_clans=[None, None]), None),
            "scheduled war": (final_match(scheduled_times=[200, 300], times=[200, 300]), "war"),
            "decided": (live(final_result_id="QF1.1"), None),
            "replaced": (live(final_superseded=True), None),
        }
        for name, (match, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(match_mode(match), expected)

    async def test_war_schedule_on_the_pairing_counts_without_a_current_match(self):
        final = EloFinal.model_construct(nodes={
            "QF1": EloFinalMatch(id="QF1", scheduled_is_war=True, scheduled_times=[200, None]),
            "QF2": EloFinalMatch(id="QF2", scheduled_is_war=True, result_id="QF2.1"),
            "QF3": EloFinalMatch(id="QF3", scheduled_is_war=False, scheduled_times=[300, 300]),
        })
        with patch.object(Match, "find") as find:
            activity = await pairing_activity(final)
        find.assert_not_called()
        self.assertEqual((activity.live, activity.war), (frozenset(), {"QF1"}))

    async def test_activity_reads_only_undecided_pairings(self):
        playing, war = live(), final_match(scheduled_times=[200, 300], times=[200, 300])
        final = EloFinal.model_construct(nodes={
            "QF1": EloFinalMatch(id="QF1", match_id=playing.id),
            "QF2": EloFinalMatch(id="QF2", match_id=war.id),
            "QF3": EloFinalMatch(id="QF3", match_id=PydanticObjectId(), result_id="QF3.1"),
            "QF4": EloFinalMatch(id="QF4"),
        })
        find = MagicMock(return_value=MagicMock(to_list=AsyncMock(return_value=[playing, war])))
        with patch.object(Match, "find", find):
            activity = await pairing_activity(final)
        self.assertEqual((activity.live, activity.war), ({"QF1"}, {"QF2"}))
        self.assertEqual(set(find.call_args.args[0]["_id"]["$in"]), {playing.id, war.id})


class TestFinalMatchView(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.final = EloFinal.model_construct(id=PydanticObjectId(), season_number=7, player_nicknames={},
                                              nickname_overrides=[])
        self.guild = MagicMock()
        self.members = {"1": MagicMock(id=1, display_name="A"), "2": MagicMock(id=2, display_name="B"),
                        "9": MagicMock(id=9, display_name="Host")}
        self.artwork = MagicMock(file_name="final-matchup.webp")

    async def view(self, node: EloFinalMatch, source: Match | None, artwork=...):
        clan = MagicMock()
        clan.name = "Host Clan"
        render = AsyncMock(return_value=self.artwork if artwork is ... else artwork)
        with (patch.object(Match, "get", AsyncMock(return_value=source)),
              patch.object(bracket_ui.Clan, "find_one", AsyncMock(return_value=clan)),
              patch.object(bracket_ui, "fetch_members", AsyncMock(
                  side_effect=lambda _guild, users: {user: self.members.get(user) for user in users})),
              patch.object(bracket_ui, "final_matchup_attachment", render)):
            embed, controls, file = await match_view(self.final, node, self.guild)
        self.render = render
        return embed, controls, file

    def node(self, **fields) -> EloFinalMatch:
        return EloFinalMatch(**{"id": "QF2", "contestants": ["1", "2"], "state": "READY", "thread_id": "5", **fields})

    async def test_live_match_card_offers_spectate_with_host_fields_and_no_matchup_art(self):
        source = live()
        embed, controls, file = await self.view(self.node(match_id=source.id, state="PLAYING",
                                                          first_actual_started_at=100), source)
        self.assertEqual(embed.title, "**QF2 · Match Started**")
        self.assertEqual(embed.author.name, "Season 7 Final")
        self.assertEqual(embed.color, GREEN_COLOR)
        self.assertIsNone(embed.description)
        self.assertEqual([(field.name, field.value) for field in embed.fields], [
            ("**Players**", "**[A](<https://discordapp.com/users/1?tab=wishlist>)** vs. "
                            "**[B](<https://discordapp.com/users/2?tab=wishlist>)**"),
            ("**Host**", "**[Host](<https://discordapp.com/users/9?tab=wishlist>)**"),
            ("**Time**", "<t:100:F>\n<t:100:R>"),
            ("**Host Clan**", f"[Host Clan]({CLAN_LINK_PREFIX}CLAN)"),
        ])
        button = controls[0].components[0]
        self.assertEqual((button.label, button.custom_id), ("Spectate", "live_spectate|TOK|100"))
        self.assertIsNone(file)
        self.assertIsNone(embed.image)
        self.render.assert_not_awaited()

    async def test_live_card_without_a_recorded_host_hides_the_host_field(self):
        source = live(hosts=[None, None])
        embed, _, _ = await self.view(self.node(match_id=source.id, state="PLAYING", first_actual_started_at=100), source)
        self.assertEqual([field.name for field in embed.fields], ["**Players**", "**Time**", "**Host Clan**"])

    async def test_unstarted_cards_show_status_and_the_matchup_art(self):
        war = final_match(scheduled_times=[200, 300], times=[200, 300])
        cases = (
            ("war-style", self.node(match_id=war.id, scheduled_times=[200, 300]), war,
             "**QF2 · Match**", "War-style match. No spectating.", ["**Players**"]),
            ("scheduled", self.node(scheduled_times=[300, 300]), None, "**QF2 · Match Scheduled**", None,
             ["**Players**", "**Time**"]),
            ("manager", self.node(state="NEEDS_MANAGER"), None, "**QF2 · Match**", "Awaiting a manager decision.",
             ["**Players**"]),
            ("not scheduled", self.node(), None, "**QF2 · Match**", "Not scheduled yet.", ["**Players**"]),
            ("not started", EloFinalMatch(id="QF2", contestants=["1", "2"], state="READY"), None, "**QF2 · Match**",
             "Not started yet.", ["**Players**"]),
        )
        for name, node, source, title, description, fields in cases:
            with self.subTest(name):
                embed, controls, file = await self.view(node, source)
                self.assertEqual((embed.title, embed.description), (title, description))
                self.assertEqual([field.name for field in embed.fields], fields)
                self.assertEqual(controls, [])
                self.assertIs(file, self.artwork)
                self.assertEqual(embed.image.url, "attachment://final-matchup.webp")
                self.render.assert_awaited_once_with(self.final, ("1", "2"), {"1": self.members["1"],
                                                                             "2": self.members["2"]})
        embed, _, _ = await self.view(self.node(scheduled_times=[300, 300]), None)
        self.assertEqual(embed.fields[1].value, "<t:300:F>\n<t:300:R>")

    async def test_war_scheduled_pairing_reads_war_style_after_its_match_is_replaced(self):
        replaced = live(final_superseded=True)
        embed, controls, _ = await self.view(self.node(match_id=replaced.id, scheduled_is_war=True,
                                                       scheduled_times=[200, None]), replaced)
        self.assertEqual((embed.title, embed.description), ("**QF2 · Match**", "War-style match. No spectating."))
        self.assertEqual(controls, [])

    async def test_failed_matchup_render_still_returns_the_card(self):
        embed, controls, file = await self.view(self.node(scheduled_times=[300, 300]), None, artwork=None)
        self.assertEqual(embed.title, "**QF2 · Match Scheduled**")
        self.assertIsNone(file)
        self.assertIsNone(embed.image)

    async def test_aborted_live_match_shows_no_matchup_art_once_a_side_started(self):
        aborted = live(times=[None, None], final_hosting_times=[None, None], scheduled_times=[None, None])
        embed, controls, file = await self.view(
            self.node(match_id=aborted.id, state="PLAYING", first_actual_started_at=100), aborted)
        self.assertEqual((embed.title, embed.description), ("**QF2 · Match**", "Not scheduled yet."))
        self.assertEqual(controls, [])
        self.assertIsNone(file)
        self.render.assert_not_awaited()


class TestFinalMatchSelect(unittest.IsolatedAsyncioTestCase):
    async def select(self, file, *, send_error: Exception | None = None):
        cog = FinalCommands(MagicMock())
        cog._access = AsyncMock()
        final = EloFinal.model_construct(id=PydanticObjectId(), season_number=7, nodes={
            "QF2": EloFinalMatch(id="QF2", contestants=["1", "2"], state="READY", thread_id="5")})
        ctx = MagicMock(spec=ipy.ComponentContext, custom_id=f"finalmatch|{final.id}", values=["QF2"],
                        defer=AsyncMock(), send=AsyncMock(side_effect=send_error), guild_id=next(iter(GUILD_IDS)))
        ctx.author.has_role.return_value = False
        embed = ipy.Embed(title="**QF2 · Match**")
        with (patch.object(views.EloFinal, "get", AsyncMock(return_value=final)),
              patch.object(views, "member_guild", AsyncMock()),
              patch.object(views, "match_view", AsyncMock(return_value=(embed, [], file)))):
            await cog.final_match_select.callback.func(cog, ctx)
        return ctx, embed

    async def test_matchup_file_is_sent_privately_then_closed(self):
        buffer = BytesIO(b"art")
        file = ipy.File(buffer, file_name="final-matchup.webp")
        ctx, embed = await self.select(file)
        ctx.send.assert_awaited_once_with(embed=embed, components=[], file=file, ephemeral=True)
        self.assertTrue(buffer.closed)

    async def test_failed_render_still_sends_the_card_and_a_failed_send_closes_the_file(self):
        ctx, embed = await self.select(None)
        ctx.send.assert_awaited_once_with(embed=embed, components=[], file=None, ephemeral=True)
        buffer = BytesIO(b"art")
        with self.assertRaises(ipy.errors.HTTPException):
            await self.select(ipy.File(buffer, file_name="final-matchup.webp"),
                              send_error=ipy.errors.HTTPException(MagicMock(status=500), "send failed"))
        self.assertTrue(buffer.closed)
