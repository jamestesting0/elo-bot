import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch, AsyncMock, PropertyMock
import sys
import os
import interactions as ipy
import coc
from beanie.odm.fields import ExpressionField
from PIL import Image

# Add project root to sys.path
sys.path.append(os.getcwd())

from elo_bot.extensions.player import PlayerCommands
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI, TOKEN_EMOJI
from elo_bot.config.ids import PLAYER_ROLE
from elo_bot.features.finals.head_to_head import render_head_to_head
from elo_bot.features.seasons.selection import SeasonWindowRow
from tests._patch_sites import patch_sites
from tests._contexts import answer_prompt

class TestPlayerCommands(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from tests._final_empty_storage import empty_final_storage
        empty_final_storage(self)
        wallet = SimpleNamespace(id="123", balance=5000, user_id="123", identity_claims=["123"])
        self.wallet_grant = self.enterContext(patch_sites(('elo_bot.features.tokens.wallets.ensure_wallet', 'elo_bot.extensions.final.betting.ensure_wallet', 'elo_bot.extensions.player.ensure_wallet'), new=AsyncMock(return_value=wallet)))
        self.deregister_write = self.enterContext(patch('elo_bot.extensions.player.deregister_player', new=AsyncMock()))
        self.enterContext(patch_sites(('elo_bot.extensions.final.betting.wallet_summary', 'elo_bot.extensions.player.wallet_summary'), new=AsyncMock(return_value=(5000, 0))))
        self.bot = MagicMock()
        self.bot.ext = {}
        self.bot.coc_client = MagicMock()
        self.bot.coc_client.get_player = AsyncMock()
        self.bot.owner = MagicMock()
        self.bot.owner.id = 999
        self.bot.match_id_choices = {}

        self.cog = PlayerCommands(self.bot)

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    async def test_game_first_registration_only_links_tag(self, mock_player):
        ctx = MagicMock(spec=ipy.SlashContext, defer=AsyncMock(), send=AsyncMock())
        ctx.user.id = 123
        mock_player.find_one = AsyncMock(side_effect=[SimpleNamespace(id="123", tag=""), None])
        update = AsyncMock(return_value=SimpleNamespace(matched_count=1))
        mock_player.get_pymongo_collection.return_value.update_one = update
        self.bot.coc_client.get_player.return_value = SimpleNamespace(tag="#TAG", name="Chief")
        await self.cog.player_register.callback.func(self.cog, ctx, player_tag="#TAG")
        update.assert_awaited_once_with(
            {"_id": "123", "user_id": "123", "tag": "", "bcc_registered": True},
            {"$set": {"tag": "#TAG", "last_known_name": "Chief"}})
        mock_player.assert_not_called()

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    async def test_player_register_success(self, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.user.id = 123
        ctx.author = MagicMock(spec=ipy.Member)
        ctx.author.add_role = AsyncMock()
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # Mock player not registered
        async def find_unregistered(*_args):
            ctx.defer.assert_awaited_once_with(ephemeral=True)
            return None

        mock_player.find_one = AsyncMock(side_effect=find_unregistered)
        mock_player.return_value.insert = AsyncMock()

        # Mock coc player
        mock_coc_player = MagicMock()
        mock_coc_player.tag = "#TAG"
        mock_coc_player.name = "RegisteredName"
        self.bot.coc_client.get_player.return_value = mock_coc_player

        # Execute
        await self.cog.player_register.callback.func(self.cog, ctx, player_tag="#TAG")

        # Verify
        mock_player.assert_called() # Constructor called
        self.assertEqual(mock_player.call_args.kwargs["last_known_name"], "RegisteredName")
        mock_player.return_value.insert.assert_awaited_once()
        ctx.author.add_role.assert_awaited_once_with(PLAYER_ROLE)
        ctx.send.assert_awaited_once()
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
        self.assertIn("registered", ctx.send.call_args[0][0])

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    async def test_player_deregister_success(self, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.has_any_role.return_value = True
        click = answer_prompt(ctx, "confirm")

        target_user = MagicMock(spec=ipy.User)
        target_user.id = 123
        target_user.mention = "@User"

        # Mock player found
        mock_player_doc = MagicMock()
        mock_player_doc.delete = AsyncMock()
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)

        # Execute
        await self.cog.player_deregister.callback(ctx, player=target_user)

        # Verify
        self.deregister_write.assert_awaited_once_with(mock_player_doc.id, mock_player_doc.user_id,
                                                       mock_player_doc.registered_at)
        self.assertEqual(click.edit_origin.await_args.kwargs["content"],
                         f"{SUCCESS_EMOJI} @User is deregistered from the system.")

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_profile_remains_available_during_maintenance(self, mock_season, mock_player):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 123
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        player = MagicMock(
            elo=1000, highest_elo=1100, tag="#TAG", wins=0, avg_stars=0, avg_destruction=0,
            opponent_avg_stars=0, opponent_avg_destruction=0, matches=[],
        )
        mock_player.find_one = AsyncMock(return_value=player)
        mock_player.find.return_value.count = AsyncMock(return_value=0)
        mock_player.elo.__gt__ = MagicMock(return_value=True)
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[])
        for error, saved_name, expected_name in [
            (coc.Maintenance(503), "LastName", "LastName"),
            (coc.Maintenance(503), None, "Unknown"),
            (coc.GatewayError(502), "LastName", "LastName"),
            (coc.errors.HTTPException(500), "LastName", "LastName"),
            (TimeoutError(), "LastName", "LastName"),
        ]:
            with self.subTest(error=type(error), saved_name=saved_name):
                self.bot.coc_client.get_player.side_effect = error
                player.last_known_name = saved_name
                ctx.send.reset_mock()
                await self.cog.player_profile.callback.func(self.cog, ctx, user=None, hidden=False)
                embed = ctx.send.await_args.kwargs.get("embed")
                self.assertIsNotNone(embed)
                self.assertIn(f"{expected_name} (#TAG)", embed.description)

        self.bot.coc_client.get_player.side_effect = coc.NotFound(404)
        ctx.send.reset_mock()
        await self.cog.player_profile.callback.func(self.cog, ctx, user=None, hidden=False)
        self.assertNotIn("embed", ctx.send.await_args.kwargs)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

        self.bot.coc_client.get_player.side_effect = coc.Forbidden(403)
        with self.assertRaises(coc.Forbidden):
            await self.cog.player_profile.callback.func(self.cog, ctx, user=None, hidden=False)

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_player_profile_success(self, mock_season, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 123
        ctx.author.display_name = "James"
        ctx.author.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/1.png"
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        # Mock player found
        mock_player_doc = MagicMock()
        mock_player_doc.elo = 1000
        mock_player_doc.highest_elo = 1100
        mock_player_doc.matches = []
        mock_player_doc.tag = "#TAG"
        mock_player_doc.wins = 10
        mock_player_doc.avg_stars = 2.5
        mock_player_doc.avg_destruction = 80.0
        mock_player_doc.opponent_avg_stars = 2.0
        mock_player_doc.opponent_avg_destruction = 70.0
        mock_player.find_one = AsyncMock(return_value=mock_player_doc)
        mock_player.find.return_value.count = AsyncMock(return_value=5) # Rank

        # Mock Player.elo > elo comparison
        mock_player.elo = MagicMock()
        mock_player.elo.__gt__ = MagicMock(return_value=True)

        # Mock coc player
        mock_coc_player = MagicMock()
        mock_coc_player.name = "TestPlayer"
        mock_coc_player.tag = "#TAG"
        mock_coc_player.share_link = "http://link"

        # Mock seasons
        season_query = mock_season.find_all.return_value.sort.return_value
        season_query.project.return_value.to_list = AsyncMock(return_value=[
            SimpleNamespace(season_number=3, start=300, end=400),
            SimpleNamespace(season_number=7, start=700, end=800),
        ])

        # Execute
        with patch("elo_bot.extensions.player.PlayerCommands.coc_client", new_callable=PropertyMock) as mock_coc_client_prop:
            mock_coc_client_prop.return_value.get_player = AsyncMock(return_value=mock_coc_player)
            await self.cog.player_profile.callback(ctx, user=None, hidden=False)

        # Verify
        season_query.project.assert_called_once_with(SeasonWindowRow)
        ctx.send.assert_called()
        embed = ctx.send.call_args[1]['embed']
        self.assertEqual(embed.title, "**Player Profile**")
        self.assertEqual((embed.author.name, embed.author.url, embed.author.icon_url),
                         ("James", "https://discord.com/users/123", "https://cdn.discordapp.com/embed/avatars/1.png"))
        self.assertIsNone(embed.thumbnail)
        self.assertIn("TestPlayer", embed.description)
        self.assertTrue(embed.description.endswith(f"**Rank:** #6 in the server\n**Tokens:** 5,000 {TOKEN_EMOJI}"))
        self.assertNotIn("__**Tokens**__", [field.name for field in embed.fields])
        season_options = ctx.send.call_args[1]['components'].options
        self.assertEqual(
            [(option.label, option.value) for option in season_options],
            [("All Seasons", "All Seasons"), ("Current Season", "Current Season"), ("Season 3", "3"),
             ("Season 7", "7")],
        )

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_player_profile_in_dm_names_recent_opponents_from_main_server(self, mock_season, mock_player):
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.author.id = 123
        ctx.guild = None
        ctx.bot = self.bot
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        main_guild = MagicMock()
        main_guild.fetch_member = AsyncMock(return_value=SimpleNamespace(id=55, display_name="Kelly"))
        self.bot.fetch_guild = AsyncMock(return_value=main_guild)
        stats = {"123": SimpleNamespace(opponent="55", elo_change=-40, stars=6, destruction=244,
                                        won=False, opponent_stars=0, opponent_destruction=0),
                 "55": SimpleNamespace(opponent="123", elo_change=40, stars=6, destruction=249)}
        player_doc = MagicMock(elo=1000, highest_elo=1100, tag="#TAG", wins=0, avg_stars=0, avg_destruction=0,
                               opponent_avg_stars=0, opponent_avg_destruction=0,
                               matches=[SimpleNamespace(id="1", time=1761900000, players=stats)])
        mock_player.find_one = AsyncMock(return_value=player_doc)
        mock_player.find.return_value.count = AsyncMock(return_value=0)
        mock_player.elo = MagicMock()
        mock_player.elo.__gt__ = MagicMock(return_value=True)
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[])
        coc_player = MagicMock(tag="#TAG", share_link="http://link")
        coc_player.name = "TestPlayer"

        with patch("elo_bot.extensions.player.PlayerCommands.coc_client", new_callable=PropertyMock) as coc_client:
            coc_client.return_value.get_player = AsyncMock(return_value=coc_player)
            await self.cog.player_profile.callback.func(self.cog, ctx, user=None, hidden=False)

        main_guild.fetch_member.assert_awaited_once_with("55")
        recent = next(field.value for field in ctx.send.await_args.kwargs["embed"].fields
                      if field.name == "__**Recent Matches**__")
        self.assertTrue(recent.startswith("vs. **[Kelly](<https://discordapp.com/users/55>)** ("))
        self.assertIn("<t:1761900000:R>", recent)

        embed = ctx.send.await_args.kwargs["embed"]
        menu = ctx.send.await_args.kwargs["components"]
        select = MagicMock(author=ctx.author, custom_id="stats_select|123", defer=AsyncMock(), edit_origin=AsyncMock())
        select.message.interaction.user = 123
        select.message.embeds = [embed]
        select.message.components = [ipy.ActionRow(menu)]
        for action in ("initial", "All Seasons"):
            with self.subTest(action=action):
                if action != "initial":
                    select.values = [action]
                    await self.cog.stats_select.callback.func(self.cog, select)
                self.assertIn(" - 2.00", embed.fields[0].value)
                self.assertIn(" - 83.00%", embed.fields[0].value)

        # A true zero counts even if its copy is stale; a missing participant has only the copy.
        player_doc.matches.extend([
            SimpleNamespace(id="2", time=150, players={
                "123": SimpleNamespace(opponent="55", stars=3, destruction=180, won=True,
                                       opponent_stars=9, opponent_destruction=300),
                "55": SimpleNamespace(stars=0, destruction=0),
            }),
            SimpleNamespace(id="3", time=160, players={
                "123": SimpleNamespace(opponent="66", stars=6, destruction=240, won=False,
                                       opponent_stars=6, opponent_destruction=270),
            }),
        ])
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list.return_value = [
            SeasonWindowRow(season_number=1, start=100, end=200)
        ]
        select.values = ["1"]
        await self.cog.stats_select.callback.func(self.cog, select)
        values = embed.fields[0].value.splitlines()
        self.assertTrue(values[0].endswith(" 1"))
        self.assertIn("1.50", values[-2])
        self.assertIn(" - 1.00", values[-2])
        self.assertIn("70.00% - 45.00%", values[-1])

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    async def test_player_h2h_displays_ranks_and_a_two_digit_record(self, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.guild_id = 1234
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        player1 = MagicMock(spec=ipy.User)
        player1.id = 123
        player1.display_name = "Player1"
        player1.username = "al.pal"
        player1.display_avatar.fetch = AsyncMock(return_value=b"")
        player1.__str__.return_value = "Player1"

        player2 = MagicMock(spec=ipy.User)
        player2.id = 456
        player2.display_name = "Player2"
        player2.username = "player2"
        player2.display_avatar.fetch = AsyncMock(return_value=b"")
        player2.__str__.return_value = "Player2"

        # Mock players found
        mock_p1_doc = SimpleNamespace(elo=1300, matches=[])
        mock_player.find_one = AsyncMock(side_effect=[mock_p1_doc, SimpleNamespace(elo=1600)])
        mock_player.elo = ExpressionField("elo")
        mock_player.find.side_effect = lambda query: SimpleNamespace(
            count=AsyncMock(return_value={1300: 101, 1600: 6}[query.query["elo"]["$gt"]]),
        )

        # Mock match against player2
        districts = dict.fromkeys(("D1", "D2", "D3"))
        mock_p1_doc.matches = [
            SimpleNamespace(id=str(index), time=1600000000, players={
                "123": SimpleNamespace(opponent="456", won=winner == "123", stars=3,
                                       destruction=100, districts=districts, elo_change=10),
                "456": SimpleNamespace(opponent="123", won=winner == "456", stars=3,
                                       destruction=100, districts=districts, elo_change=-10),
            })
            for index, winner in enumerate(["123"] * 12 + ["456"] * 10 + [None], 1)
        ]

        sent = []

        async def capture(*, embed, file=None, ephemeral):
            self.assertIsNotNone(file, "H2H should attach its graphic")
            sent.append((embed, file.file_name, file.description, file.file.getvalue(), ephemeral))

        ctx.send.side_effect = capture
        await self.cog.player_h2h.callback.func(self.cog, ctx, player1, player2, hidden=False)

        [(embed, filename, alt_text, rendered, ephemeral)] = sent
        self.assertEqual(embed.title, "**H2H Against Player2**")
        self.assertEqual((embed.author.name, embed.author.url), ("Player1", "https://discord.com/users/123"))
        self.assertIn("12 - 10", embed.description)
        self.assertEqual(embed.images[0].url, f"attachment://{filename}")
        self.assertFalse(ephemeral)
        self.assertIsNone(alt_text)
        with Image.open(BytesIO(rendered)) as ranked:
            self.assertEqual(ranked.size, (1672, 941))

        player1.display_name = "Al Pal | (っ◔ᴗ◔)っ ♥ asmo ♥"
        mock_player.find_one.side_effect = [mock_p1_doc, SimpleNamespace(elo=1600)]
        with patch("elo_bot.features.finals.graphic_labels.FALLBACK_FONTS", ()):
            await self.cog.player_h2h.callback.func(self.cog, ctx, player1, player2, hidden=False)
        fallback_embed, _, _, fallback_png, _ = sent[-1]
        self.assertEqual(fallback_embed.author.name, player1.display_name)
        expected = render_head_to_head(("al.pal", "Player2"), (None, None), (102, 7), (12, 10))
        self.assertEqual(fallback_png, expected)

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.RecordedMatch")
    async def test_player_matches_shows_the_selected_player_and_opponent(self, recorded_match, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.guild = MagicMock()
        ctx.send = AsyncMock()

        user = ipy.User.from_dict({"id": "123", "username": "james", "global_name": "James",
                                   "discriminator": "0", "avatar": None}, self.bot)
        opponent = ipy.User.from_dict({"id": "456", "username": "nasa", "global_name": "NASA",
                                       "discriminator": "0", "avatar": None}, self.bot)
        ctx.guild.fetch_member = AsyncMock(side_effect={"123": user, "456": opponent}.get)

        # Mock player found with matches
        mock_p_doc = MagicMock()
        districts = dict.fromkeys(("Barbarian Camp", "Balloon Lagoon", "Dragon Cliffs"),
                                  SimpleNamespace(stars=3, destruction=100))
        mock_match = SimpleNamespace(id="1", time=1_700_000_000, players={
            "123": SimpleNamespace(opponent="456", stars=9, destruction=300, districts=districts, elo_change=30),
            "456": SimpleNamespace(opponent="123", stars=9, destruction=300, districts=districts, elo_change=-30),
        })
        mock_p_doc.matches = [mock_match]
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        recorded_match.find_one = AsyncMock(return_value=mock_match)

        for author, options in ((opponent, {"user": user}), (user, {})):
            with self.subTest(selected=bool(options)):
                ctx.author = author
                await self.cog.player_matches.callback.func(self.cog, ctx, **options)
                response = ctx.send.await_args.kwargs
                embed = response["embed"]
                self.assertEqual(embed.title, "**vs. NASA (1)**")
                self.assertEqual((embed.author.name, embed.author.url), ("James", "https://discord.com/users/123"))
                self.assertEqual(embed.description.splitlines()[0], "<t:1700000000:F>")
                self.assertIn("**Final Score**", embed.description)
                self.assertEqual(response["components"].components[1].custom_id, "match_right|123|0")

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.construct_match_embed", new_callable=AsyncMock)
    async def test_player_matches_opens_the_pager_at_the_requested_match(self, construct, mock_player):
        user = MagicMock(spec=ipy.User)
        user.id = 123
        embed = MagicMock(spec=ipy.Embed)
        construct.return_value = embed
        mock_player.find_one = AsyncMock(return_value=MagicMock(matches=[SimpleNamespace(id=str(match_id))
                                                                         for match_id in (5, 9, 7)]))
        for hidden in (False, True):
            with self.subTest(hidden=hidden):
                ctx = MagicMock(spec=ipy.SlashContext)
                ctx.send = AsyncMock()
                ctx.author.id = 123 if hidden else 456
                options = {} if hidden else {"user": user}

                await self.cog.player_matches.callback.func(self.cog, ctx, match_id="7", hidden=hidden, **options)

                # Newest first: 9, 7, 5, so match 7 is the middle page and both arrows work.
                construct.assert_awaited_with(self.cog.bot, ctx.guild, "7", "123")
                self.assertIs(ctx.send.await_args.kwargs["embed"], embed)
                self.assertEqual(ctx.send.await_args.kwargs["ephemeral"], hidden)
                arrows = ctx.send.await_args.kwargs["components"].components
                self.assertEqual([(arrow.custom_id, arrow.disabled) for arrow in arrows],
                                 [("match_left|123|1", False), ("match_right|123|1", False)])

        # A recorded match missing from the player's cached list opens on its own, as the match search did.
        construct.side_effect = None
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.send = AsyncMock()
        await self.cog.player_matches.callback.func(self.cog, ctx, user=user, match_id="8", hidden=False)
        construct.assert_awaited_with(self.cog.bot, ctx.guild, "8", "123")
        ctx.send.assert_awaited_once_with(embed=embed, ephemeral=False)

        for label, match_id, failure in (("uncached, not the player's", "8", KeyError("123")),
                                         ("inconsistent data", "7", KeyError("7"))):
            with self.subTest(label):
                construct.side_effect = failure
                ctx = MagicMock(spec=ipy.SlashContext)
                ctx.send = AsyncMock()

                await self.cog.player_matches.callback.func(self.cog, ctx, user=user, match_id=match_id, hidden=False)

                ctx.send.assert_awaited_once_with(
                    f"{ERROR_EMOJI} The match data is inconsistent and cannot be displayed. "
                    f"Make sure the match actually exists for this player.", ephemeral=True)

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_player_hitrates_success(self, mock_season, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.SlashContext)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        user = MagicMock(spec=ipy.User)
        user.id = 123
        user.__str__.return_value = "Player1"
        user.display_name = "Player One"

        # Mock player found with matches
        mock_p_doc = MagicMock()
        mock_match = MagicMock()
        mock_match.time = 1600000000
        mock_match.players = {
            "123": MagicMock(districts={
                "Barbarian Camp": MagicMock(stars=3, destruction=100),
                "Wizard Valley": MagicMock(stars=2, destruction=80)
            })
        }
        mock_p_doc.matches = [mock_match]
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Mock seasons
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[
            SimpleNamespace(season_number=3, start=300, end=400),
            SimpleNamespace(season_number=7, start=700, end=800),
        ])

        for author, options in ((MagicMock(id=456), {"user": user}), (user, {})):
            with self.subTest(selected=bool(options)):
                ctx.author = author
                await self.cog.player_hitrates.callback.func(self.cog, ctx, **options)
                response = ctx.send.await_args.kwargs
                embed, select = response["embed"], response["components"]
                self.assertEqual(embed.title, "**Hit Rates**")
                self.assertEqual((embed.author.name, embed.author.url), ("Player One", "https://discord.com/users/123"))
                self.assertIn("Barbarian Camp", embed.description)
                self.assertIn("Wizard Valley", embed.description)
                self.assertEqual(select.custom_id, "hitrates_select|123")
                self.assertEqual(
                    [(option.label, option.value) for option in select.options],
                    [("All Seasons", "All Seasons"), ("Current Season", "Current Season"), ("Season 3", "3"),
                     ("Season 7", "7")],
                )

    @patch("elo_bot.extensions.player.Queue")
    @patch("elo_bot.extensions.player.Match")
    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    async def test_elo_select_success(self, mock_player, mock_match, mock_queue):
        # Setup
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.values = ["1050"]
        ctx.send = AsyncMock()
        ctx.message.components = [ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=value, value=value) for value in ("950", "1050", "1150")),
            custom_id="elo_select",
        ))]

        # Mock queue (empty)
        mock_queue.find_all.return_value.to_list = AsyncMock(return_value=[])

        # Mock mixed_queue (empty)
        self.cog.bot.ext = {} # Reset ext
        # Mock match (not in match)
        mock_match.find.return_value.exists = AsyncMock(return_value=False)

        # Mock player found
        mock_p_doc = MagicMock()
        mock_p_doc.matches = []
        mock_p_doc.save_changes = AsyncMock()
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Execute
        await self.cog.elo_select.callback(ctx)

        # Verify
        mock_p_doc.save_changes.assert_called_once()
        self.assertEqual(mock_p_doc.elo, 1050)
        self.assertEqual(mock_p_doc.highest_elo, 1050)
        # The registration message shows the choice; no separate confirmation is sent.
        edit = ctx.edit_origin.await_args.kwargs
        self.assertIn("Starting Elo: `1050`", edit["content"])
        menu = edit["components"][0].components[0]
        self.assertEqual([option.value for option in menu.options if option.default], ["1050"])
        ctx.send.assert_not_awaited()

        # A cancelled game search is absent from both Discord queues and history.
        update = AsyncMock(return_value=SimpleNamespace(matched_count=0))
        mock_player.get_pymongo_collection.return_value.update_one = update
        mock_p_doc.save_changes.reset_mock()
        with patch("elo_bot.extensions.player.QUEUE_OPERATION_LOCK.shared", True):
            await self.cog.elo_select.callback(ctx)
        self.assertEqual(update.await_args.args[0]["bcc_first_entry"], {"$exists": False})
        # A lower starting choice must never take back an unlocked Clan House.
        self.assertEqual(update.await_args.args[1], {"$set": {"elo": 1050}, "$max": {"highest_elo": 1050}})
        self.assertIn("locked", ctx.edit_origin.await_args.kwargs["content"])
        self.assertEqual(ctx.edit_origin.await_args.kwargs["components"], [])
        mock_p_doc.save_changes.assert_not_called()

        # Once the player has played, the select is replaced by the reason and nothing is saved.
        mock_p_doc.matches = ["played"]
        mock_p_doc.save_changes.reset_mock()
        await self.cog.elo_select.callback(ctx)
        mock_p_doc.save_changes.assert_not_called()
        edit = ctx.edit_origin.await_args.kwargs
        self.assertIn("after playing a match", edit["content"])
        self.assertEqual(edit["components"], [])

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_stats_select_success(self, mock_season, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user = 123
        ctx.custom_id = "stats_select|123"
        ctx.values = ["All Seasons"]
        ctx.edit_origin = AsyncMock()
        ctx.message.components = [ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=value, value=value, default=value == "Current Season")
              for value in ("All Seasons", "Current Season")),
            custom_id="stats_select|123",
        ))]
        ctx.message.embeds = [MagicMock()]
        ctx.message.embeds[0].fields = [MagicMock()]

        # Mock player found
        mock_p_doc = MagicMock()
        mock_p_doc.matches = []
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Mock seasons
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[])

        # Execute
        await self.cog.stats_select.callback(ctx)

        # Verify
        ctx.edit_origin.assert_called()
        self.assertIn("Statistics (All Seasons)", ctx.message.embeds[0].fields[0].name)
        menu = ctx.edit_origin.await_args.kwargs["components"][0].components[0]
        self.assertEqual([option.value for option in menu.options if option.default], ["All Seasons"])

    async def test_match_history_arrow_handles_removed_results(self):
        ctx = MagicMock(spec=ipy.ComponentContext, edit_origin=AsyncMock(), send=AsyncMock())
        ctx.author.id = ctx.message.interaction.user = 123
        ctx.custom_id = "match_right|456|1"
        embed = ipy.Embed(description="Remaining match")
        with (
            patch("elo_bot.extensions.player.Player") as players,
            patch("elo_bot.extensions.player.construct_match_embed", new=AsyncMock(return_value=embed)),
        ):
            players.find_one = AsyncMock(return_value=SimpleNamespace(matches=[SimpleNamespace(id="5")]))
            await self.cog.match_right_button.callback.func(self.cog, ctx)

            payload = ctx.edit_origin.await_args.kwargs
            self.assertEqual(payload["embed"].description, "Remaining match")
            self.assertTrue(all(button.disabled for button in payload["components"].components))

            players.find_one.return_value = None
            await self.cog.match_right_button.callback.func(self.cog, ctx)

        payload = ctx.edit_origin.await_args.kwargs
        self.assertIn("No matches", payload["embed"].description)
        self.assertEqual(payload["components"], [])

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.construct_match_embed")
    async def test_match_right_button_success(self, mock_construct_match_embed, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user = 123
        ctx.custom_id = "match_right|123|0"
        ctx.edit_origin = AsyncMock()

        # Mock player found with matches
        mock_p_doc = MagicMock()
        mock_match1 = MagicMock()
        mock_match1.id = "1"
        mock_match2 = MagicMock()
        mock_match2.id = "2"
        # Sorted by ID descending: [match2, match1]
        # Index 0 is match2 (ID "2")
        # Index 1 is match1 (ID "1")
        mock_p_doc.matches = [mock_match1, mock_match2]
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Mock construct_match_embed
        mock_embed = MagicMock(spec=ipy.Embed)
        mock_construct_match_embed.return_value = mock_embed

        # Execute
        # Requesting index 0 -> next is index 1 -> match1 (ID "1")
        await self.cog.match_right_button.callback(ctx)

        # Verify
        mock_construct_match_embed.assert_called_with(unittest.mock.ANY, ctx.guild, "1", "123")
        ctx.edit_origin.assert_called()

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.construct_match_embed")
    async def test_match_left_button_success(self, mock_construct_match_embed, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user = 123
        ctx.custom_id = "match_left|123|1"
        ctx.edit_origin = AsyncMock()

        # Mock player found with matches
        mock_p_doc = MagicMock()
        mock_match1 = MagicMock()
        mock_match1.id = "1"
        mock_match2 = MagicMock()
        mock_match2.id = "2"
        # Sorted by ID descending: [match2, match1]
        # Index 0 is match2 (ID "2")
        # Index 1 is match1 (ID "1")
        mock_p_doc.matches = [mock_match1, mock_match2]
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Mock construct_match_embed
        mock_embed = MagicMock(spec=ipy.Embed)
        mock_construct_match_embed.return_value = mock_embed

        # Execute
        # Requesting index 1 -> prev is index 0 -> match2 (ID "2")
        await self.cog.match_left_button.callback(ctx)

        # Verify
        mock_construct_match_embed.assert_called_with(unittest.mock.ANY, ctx.guild, "2", "123")
        ctx.edit_origin.assert_called()

    @patch_sites(('elo_bot.extensions.player.Player', 'elo_bot.features.players.match_choices.Player'))
    @patch("elo_bot.extensions.player.Season")
    async def test_hitrates_select_success(self, mock_season, mock_player):
        # Setup
        ctx = MagicMock(spec=ipy.ComponentContext)
        ctx.author.id = 123
        ctx.message.interaction.user = 123
        ctx.custom_id = "hitrates_select|123"
        ctx.values = ["All Seasons"]
        ctx.edit_origin = AsyncMock()
        ctx.message.embeds = [MagicMock()]
        ctx.message.embeds[0].fields = [MagicMock()]

        # Mock player found
        mock_p_doc = MagicMock()
        mock_p_doc.matches = []
        mock_player.find_one = AsyncMock(return_value=mock_p_doc)

        # Mock seasons
        mock_season.find_all.return_value.sort.return_value.project.return_value.to_list = AsyncMock(return_value=[])

        # Execute
        await self.cog.hitrates_select.callback(ctx)

        # Verify
        ctx.edit_origin.assert_called()
        self.assertEqual(ctx.message.embeds[0].fields[0].value, "All Seasons")
        self.assertEqual(ctx.message.embeds[0].description, "No hits in this season.")

if __name__ == "__main__":
    unittest.main()
