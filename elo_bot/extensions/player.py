import asyncio
import logging
import re
import time

import aiohttp
import anyio
import coc

import interactions as ipy
from elo_bot.config.ids import BOT_ID, LVL1_ROLES, LVL3_ROLES, MAIN_GUILD, PLAYER_ROLE
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image, profile_author
from elo_bot.config.emojis import (
    DISTRICT_EMOJI, ERROR_EMOJI, IMPORTANT_EMOJI, LEAGUE_EMOJIS, LOSS_EMOJI, STAR_EMOJI, SUCCESS_EMOJI, TOKEN_EMOJI, WIN_EMOJI,
)
from elo_bot.config.game import DISTRICT_ORDER, LEAGUES
from elo_bot.discord.decorators import create_async_task, ignore_repeated_clicks, lock_files
from elo_bot.db import Match, Player, RecordedMatch, Queue, Season
from elo_bot.features.seasons.selection import SeasonWindowRow, interpret_season_string
from elo_bot.discord.members import fetch_member_otherwise_user, member_guild
from elo_bot.discord.mentions import fetch_members, mention_user
from elo_bot.discord.pagination import clamp_page
from elo_bot.discord.files import memory_file
from elo_bot.discord.interactions import confirm_prompt, reply_privately
from elo_bot.features.leaderboards.stats import (
    get_season_matches, get_winrate, get_avg_stars, get_avg_destruction, get_opponent_avg_stars,
    get_opponent_avg_destruction, get_wins,
)
from elo_bot.features.players.match_choices import _option_user_id
from elo_bot.features.players.match_choices import fallback_global_match_choices
from elo_bot.features.players.match_choices import hydrate_match_id_choice_names
from elo_bot.features.players.match_choices import publish_match_id_choices
from elo_bot.features.players.match_choices import select_match_id_choices
from elo_bot.features.finals.administration import guard_deregistration, deregister_player
from elo_bot.features.finals.head_to_head import matchup_avatar, render_head_to_head
from elo_bot.core.finals import FinalError
from elo_bot.core.links import generate_player_link
from elo_bot.features.tokens.wallets import ensure_wallet, wallet_summary
from elo_bot.features.players.preferences import (
    blocked_changes,
    blocked_page,
    blocked_version,
    PRESET_FIELDS,
    district_changes,
    fallback_changes,
    settings_view,
)
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK
from elo_bot.features.queue.state import autoqueue_expiry


async def construct_match_embed(bot: ipy.Client, guild: ipy.Guild, match_id: str, player_id: str) -> ipy.Embed:
    match = await RecordedMatch.find_one(RecordedMatch.id == match_id)
    if not match:
        embed = ipy.Embed(
            title="**Match not Found**",
            description=f"ID: `{match_id}`",
            color=embed_color()
        )
        embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
        return embed

    player_result = match.players[player_id]
    opponent_id = player_result.opponent
    opponent_result = match.players[opponent_id]
    player_districts = list(player_result.districts.keys())

    match_info = ""
    for i in range(3):
        district = player_districts[i]
        match_info += (f"{DISTRICT_EMOJI} **{district}**\n"
                       f"{player_result.districts[district].stars}{STAR_EMOJI} "
                       f"{player_result.districts[district].destruction}% - "
                       f"{opponent_result.districts[district].stars}{STAR_EMOJI} "
                       f"{opponent_result.districts[district].destruction}%\n\n")

    match_info += (f"**Final Score**\n"
                   f"{player_result.stars}{STAR_EMOJI} {player_result.destruction}% - "
                   f"{opponent_result.stars}{STAR_EMOJI} {opponent_result.destruction}%")

    elo_change = f"Elo change: {LOSS_EMOJI} {player_result.elo_change}"
    if player_result.elo_change > 0:
        elo_change = f"Elo change: {WIN_EMOJI} +{player_result.elo_change}"

    player = await fetch_member_otherwise_user(guild, bot, player_id)
    opponent = await fetch_member_otherwise_user(guild, bot, opponent_id)

    embed = ipy.Embed(
        author=profile_author(player),
        title=f"**vs. {opponent.display_name if opponent else 'Unknown Player'} ({match_id})**",
        description=f"{ipy.Timestamp.fromtimestamp(match.time).format(ipy.TimestampStyles.LongDateTime)}\n"
                    f"{ipy.Timestamp.fromtimestamp(match.time).format(ipy.TimestampStyles.RelativeTime)}\n"
                    f"{elo_change}\n\n"
                    f"{match_info}",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color()
    )

    return embed


def get_matches_against(player_matches: list[RecordedMatch],
                        player_id: str, opponent_id: str) -> list[RecordedMatch]:
    matches = []
    for m in player_matches:
        if m.players[player_id].opponent == opponent_id:
            matches.append(m)

    return matches



def _with_chosen_season(ctx: ipy.ComponentContext) -> list[ipy.ActionRow]:
    """The view's components with the picked season marked, so the select shows what the embed shows."""
    for option in ctx.message.components[0].components[0].options:
        option.default = option.value == ctx.values[0]
    return ctx.message.components

NOT_REGISTERED = (f"{ERROR_EMOJI} You are not registered in the elo system, "
                  f"please register using the command `/player register`.")


class PlayerCommands(ipy.Extension):
    def __init__(self, bot):
        self.bot: ipy.Client = bot

    @property
    def coc_client(self) -> coc.Client:
        return self.bot.coc_client

    base = ipy.SlashCommand(name="player", description="", dm_permission=True)

    @base.subcommand(sub_cmd_name="settings",
                     sub_cmd_description="Autoqueue, challenges, blocked challengers, Capital Peak and district presets")
    async def player_settings(self, ctx: ipy.SlashContext):
        await ctx.defer(ephemeral=True)
        player = await Player.find_one(Player.user_id == str(ctx.author.id))
        if not player:
            await ctx.send(NOT_REGISTERED, ephemeral=True)
            return
        await ctx.send(components=await self._settings_panel(ctx, player, 0), ephemeral=True,
                       allowed_mentions=ipy.AllowedMentions.none())

    async def _blocked_users(self, ctx: ipy.BaseContext, player: Player,
                             page: int) -> tuple[dict[str, str], set[str]]:
        """Links for the page's blocked users, and those Discord can show: members, else users it still knows."""
        _, _, users = blocked_page(player, page)
        if not users:
            return {}, set()
        members = await fetch_members(await member_guild(ctx), users)
        missing = [user for user, member in members.items() if member is None]
        for user, found in zip(missing, await asyncio.gather(*(self.bot.fetch_user(user) for user in missing))):
            members[user] = found
        return ({user: mention_user(member, user) for user, member in members.items()},
                {user for user, member in members.items() if member is not None})

    async def _settings_panel(self, ctx: ipy.BaseContext, player: Player,
                              page: int) -> list[ipy.ContainerComponent | ipy.ActionRow]:
        """The full component list: every send and redraw replaces the card and its controls together."""
        return settings_view(player, page, *await self._blocked_users(ctx, player, page))

    async def _panel_player(self, ctx: ipy.ComponentContext) -> Player | None:
        """The clicking player, after the owner check and the deferral; None once answered."""
        if ctx.custom_id.split("|")[2] != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return None
        await ctx.defer(edit_origin=True)
        player = await Player.find_one(Player.user_id == str(ctx.author.id))
        if not player:
            await reply_privately(ctx, NOT_REGISTERED)
        return player

    async def _is_lvl3(self, ctx: ipy.ComponentContext) -> bool:
        """`has_any_role` is always False outside a server, so a panel used in DMs checks the main server member."""
        member = ctx.author if ctx.guild else await (await member_guild(ctx)).fetch_member(ctx.author.id)
        return member is not None and any(member.has_role(role) for role in LVL3_ROLES)

    async def _redraw_settings(self, ctx: ipy.ComponentContext, player: Player, page: int, *,
                               saved: bool = True) -> None:
        """Redraw on `page`, clamped. After a committed change, a failed redraw says the change was saved."""
        # Beanie's set and update return the stored document, so `player` is already current.
        try:
            panel = await self._settings_panel(ctx, player, page)
            await ctx.edit_origin(components=panel, allowed_mentions=ipy.AllowedMentions.none())
        except ipy.errors.HTTPException as error:
            if not saved:
                raise
            logging.warning("Player settings redraw after a saved change failed: %s", type(error).__name__)
            await reply_privately(ctx, f"{IMPORTANT_EMOJI} Your change was saved, but this panel could not refresh. "
                                       "Run `/player settings` to see it.")

    async def _set_toggle(self, ctx: ipy.ComponentContext, player: Player, field: str, value: bool,
                          page: int) -> None:
        """Set an on/off setting only from the state its button was drawn from, the opposite of `value`.

        Both settings default to on, so a player stored before the field existed counts as on.
        """
        drawn = {"$ne": False} if not value else False
        result = await Player.get_pymongo_collection().update_one(
            {"_id": player.id, field: drawn}, {"$set": {field: value}})
        player = await Player.find_one({"_id": player.id}) or player
        if result.matched_count == 1:
            await self._redraw_settings(ctx, player, page)
            return
        await self._redraw_settings(ctx, player, page, saved=False)
        await reply_privately(ctx, f"{IMPORTANT_EMOJI} This changed since the panel opened.")

    @ipy.component_callback(re.compile(r"^settings\|blockedpage\|\d+\|\d+$"))
    @ignore_repeated_clicks
    async def settings_blocked_page(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        await self._redraw_settings(ctx, player, int(ctx.custom_id.split("|")[3]), saved=False)

    @ipy.component_callback(re.compile(r"^settings\|autoqueue\|\d+\|\d+$"))
    async def settings_autoqueue(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        choice = ctx.values[0]
        await player.set({"auto_queue": "0" if choice == "Off" else autoqueue_expiry(choice)})
        await self._redraw_settings(ctx, player, int(ctx.custom_id.split("|")[3]))

    @ipy.component_callback(re.compile(r"^settings\|capital_peak\|\d+\|(on|off)\|\d+$"))
    @ignore_repeated_clicks
    async def settings_capital_peak(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        _, _, _, state, page = ctx.custom_id.split("|")
        await self._set_toggle(ctx, player, "capital_peak_enabled", state == "on", int(page))

    @ipy.component_callback(re.compile(r"^settings\|challenges\|\d+\|(on|off)\|\d+$"))
    @ignore_repeated_clicks
    async def settings_challenges(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        if not await self._is_lvl3(ctx):
            await reply_privately(ctx, f"{ERROR_EMOJI} You do not have permission to run this command!")
            return
        _, _, _, state, page = ctx.custom_id.split("|")
        await self._set_toggle(ctx, player, "challenge", state == "on", int(page))

    @ipy.component_callback(re.compile(r"^settings\|blocked\|\d+\|\d+\|[0-9a-f]{8}$"))
    async def settings_blocked(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        if not await self._is_lvl3(ctx):
            await reply_privately(ctx, f"{ERROR_EMOJI} You do not have permission to run this command!")
            return
        _, _, _, raw_page, version = ctx.custom_id.split("|")
        page, _, _ = blocked_page(player, int(raw_page))
        _, resolved = await self._blocked_users(ctx, player, page)
        shown = [user for user in blocked_page(player, page)[2] if user in resolved]
        if version != blocked_version(page, shown):
            await self._redraw_settings(ctx, player, page, saved=False)
            await reply_privately(ctx, f"{IMPORTANT_EMOJI} Your blocked challengers changed since this panel opened, "
                                       f"so nothing changed. Choose again.")
            return
        selected = [str(getattr(user, "id", user)) for user in ctx.values]
        blocked, unblocked = blocked_changes(shown, selected)
        if blocked or unblocked:
            # One write of the whole list, made only while the stored list is the one this page was drawn from;
            # an empty list also matches a player stored before the field existed. Only the difference changes, so
            # users on other pages, and IDs the select could not show, stay blocked.
            current = player.blocked_users
            updated = [user for user in current if user not in unblocked] + [user for user in blocked
                                                                             if user not in current]
            drawn = current if current else {"$in": [None, []]}
            result = await Player.get_pymongo_collection().update_one(
                {"_id": player.id, "blocked_users": drawn}, {"$set": {"blocked_users": updated}})
            player = await Player.find_one({"_id": player.id}) or player
            if result.matched_count != 1:
                await self._redraw_settings(ctx, player, page, saved=False)
                await reply_privately(ctx, f"{IMPORTANT_EMOJI} Your blocked challengers changed since this panel "
                                           f"opened, so nothing changed. Choose again.")
                return
        await self._redraw_settings(ctx, player, page)

    @ipy.component_callback(re.compile(r"^districts\|(fallback)?[0-2]\|\d+\|\d+$"))
    async def districts_select(self, ctx: ipy.ComponentContext):
        if not (player := await self._panel_player(ctx)):
            return
        _, target, _, page = ctx.custom_id.split("|")
        # The change is computed from the stored fields as they are, which may be missing or null on old documents.
        collection = Player.get_pymongo_collection()
        stored = await collection.find_one({"_id": player.id}, dict.fromkeys(PRESET_FIELDS, 1)) or {}
        if target.startswith("fallback"):
            changes = fallback_changes(stored, int(target.removeprefix("fallback")), ctx.values[0])
        else:
            changes = district_changes(stored, int(target), ctx.values[0])
        # A stale select (its district changed in another panel) writes nothing, and a change that lost a race with
        # another one is not written over it: either way the redraw shows the current state. A null condition also
        # matches a missing field.
        saved = False
        if changes:
            result = await collection.update_one(
                {"_id": player.id, **{field: stored.get(field) for field in PRESET_FIELDS}}, {"$set": changes},
            )
            saved = result.matched_count == 1
        player = await Player.find_one({"_id": player.id}) or player
        await self._redraw_settings(ctx, player, int(page), saved=saved)

    @base.subcommand(sub_cmd_name="h2h", sub_cmd_description="See head to head result of 2 players")
    @ipy.slash_option(
        name="player1",
        description="The 1st player",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="player2",
        description="The 2nd player",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def player_h2h(self, ctx: ipy.SlashContext, player1: ipy.User, player2: ipy.User,
                         hidden: bool = False):
        await ctx.defer(ephemeral=hidden)

        p1_doc = await Player.find_one(Player.user_id == str(player1.id), fetch_links=True)
        if not p1_doc:
            await ctx.send(f"{ERROR_EMOJI} {player1.mention} is not registered in Elo.",
                           ephemeral=hidden)

            return

        p2_doc = await Player.find_one(Player.user_id == str(player2.id))
        if not p2_doc:
            await ctx.send(f"{ERROR_EMOJI} {player2.mention} is not registered in Elo.",
                           ephemeral=hidden)

            return

        matches_against_player2 = []
        player1_id = str(player1.id)
        player2_id = str(player2.id)

        for match in p1_doc.matches:
            if player1_id in match.players and match.players[player1_id].opponent == player2_id:
                matches_against_player2.append(match)

        if not matches_against_player2:
            await ctx.send(f"{ERROR_EMOJI} {player1.mention} have no matches against {player2.mention}.",
                           ephemeral=hidden)

            return

        # get statistics
        wins = 0
        losses = 0
        total_stars = 0
        total_destruction = 0
        opp_total_stars = 0
        opp_total_destruction = 0
        districts = {}

        for match in matches_against_player2:
            p1_stats = match.players[player1_id]
            p2_stats = match.players[player2_id]

            if p1_stats.won:
                wins += 1
            elif p2_stats.won:
                losses += 1

            total_stars += p1_stats.stars
            total_destruction += p1_stats.destruction
            opp_total_stars += p2_stats.stars
            opp_total_destruction += p2_stats.destruction

            for district in p1_stats.districts.keys():
                districts.setdefault(district, 0)
                districts[district] += 1

        sorted_districts = sorted(districts.items(), key=lambda x: x[1], reverse=True)
        match_count = len(matches_against_player2)
        avg_stars = total_stars / match_count
        avg_destruction = total_destruction / match_count
        opp_avg_stars = opp_total_stars / match_count
        opp_avg_destruction = opp_total_destruction / match_count

        # get recent matches
        recent_matches = ""
        count = 0
        sorted_matches = sorted(matches_against_player2, key=lambda m: int(m.id), reverse=True)
        for match in sorted_matches:
            if count >= 6:
                break

            p1_stats = match.players[player1_id]
            p2_stats = match.players[player2_id]

            elo_change_str = f"{LOSS_EMOJI}{p1_stats.elo_change}"
            if p1_stats.elo_change > 0:
                elo_change_str = f"{WIN_EMOJI}+{p1_stats.elo_change}"

            match_ts = ipy.Timestamp.fromtimestamp(match.time).format(style=ipy.TimestampStyles.RelativeTime)
            recent_matches += f"{match_ts} ({elo_change_str})\n" \
                              f"{p1_stats.stars}{STAR_EMOJI} {p1_stats.destruction}% - " \
                              f"{p2_stats.stars}{STAR_EMOJI} {p2_stats.destruction}%\n"
            count += 1

        recent_matches = "No recent matches." if not recent_matches else recent_matches

        embed = ipy.Embed(
            title=f"**H2H Against {player2.display_name}**",
            author=profile_author(player1),
            description=f"**Results:** {wins} - {losses}\n"
                        f"**Stars:** {avg_stars:.2f}{STAR_EMOJI} - {opp_avg_stars:.2f}{STAR_EMOJI}\n"
                        f"**Destruction:** {avg_destruction:.2f}% - {opp_avg_destruction:.2f}%\n"
                        f"**Popular Districts:**\n"
                        f"1. {DISTRICT_EMOJI} {sorted_districts[0][0]} `{sorted_districts[0][1]}`\n"
                        f"2. {DISTRICT_EMOJI} {sorted_districts[1][0]} `{sorted_districts[1][1]}`\n"
                        f"3. {DISTRICT_EMOJI} {sorted_districts[2][0]} `{sorted_districts[2][1]}`\n",
            fields=[
                ipy.EmbedField(
                    name="__**Recent Matches**__",
                    value=recent_matches
                )
            ],
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color()
        )

        ranks = (1 + await Player.find(Player.elo > p1_doc.elo).count(),
                 1 + await Player.find(Player.elo > p2_doc.elo).count())
        portraits = (await matchup_avatar(player1), await matchup_avatar(player2))
        names = (player1.display_name, player2.display_name)
        usernames = (player1.username, player2.username)
        try:
            rendered = await anyio.to_thread.run_sync(render_head_to_head, names, portraits, ranks,
                                                      (wins, losses), usernames)
        except (OSError, FinalError):
            logging.exception("Could not render the head-to-head graphic")
            await ctx.send(embed=embed, ephemeral=hidden)
        else:
            embed.set_image(url="attachment://head-to-head.png")
            await ctx.send(embed=embed, file=memory_file(rendered, "head-to-head.png"), ephemeral=hidden)

    @base.subcommand(sub_cmd_name="deregister", sub_cmd_description="Deregister a player from the elo system")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player you want to deregister",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    async def player_deregister(self, ctx: ipy.SlashContext, player: ipy.User):
        try:
            await guard_deregistration(str(player.id))
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        p_doc = await Player.find_one(Player.user_id == str(player.id))
        if not p_doc:
            await ctx.send(f"{ERROR_EMOJI} {player.mention} is not in the system.", ephemeral=True)

            return

        used = await confirm_prompt(
            ctx, f"Are you sure that you would like to **deregister** {player.mention}? Their player data is "
                 "deleted.\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            return
        try:
            await deregister_player(p_doc.id, p_doc.user_id, p_doc.registered_at)
        except FinalError as error:
            await used.edit_origin(content=f"{ERROR_EMOJI} {error}", components=[])
            return

        await used.edit_origin(content=f"{SUCCESS_EMOJI} {player.mention} is deregistered from the system.",
                               components=[])

    @base.subcommand(sub_cmd_name="register", sub_cmd_description="Register for the elo system")
    @ipy.slash_option(
        name="player_tag",
        description="Your in-game account tag",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def player_register(self, ctx: ipy.SlashContext | ipy.ModalContext, player_tag: str):
        await ctx.defer(ephemeral=True)
        p_doc = await Player.find_one(Player.user_id == str(ctx.user.id))
        if p_doc and p_doc.tag:
            await ctx.send(f"{ERROR_EMOJI} You are already registered in the system.", ephemeral=True)

            return

        try:
            player: coc.Player = await self.coc_client.get_player(player_tag)
        except coc.errors.NotFound:
            await ctx.send(f"{ERROR_EMOJI} The player tag you have provided is invalid.", ephemeral=True)
            return
        except coc.errors.Maintenance:
            await ctx.send(f"{ERROR_EMOJI} Please try again after the maintenance break has ended.",
                           ephemeral=True)
            return

        # check if the tag is already linked to another player
        existing_tag_doc = await Player.find_one(Player.tag == player.tag)
        if existing_tag_doc:
            await ctx.send(f"{ERROR_EMOJI} The player tag is already linked to another player.",
                           ephemeral=True)

            return

        # Game-first registration owns the Elo history already. Only attach
        # the validated Clash identity, even if a game settles during lookup.
        if p_doc:
            linked = await Player.get_pymongo_collection().update_one({
                "_id": p_doc.id, "user_id": str(ctx.user.id), "tag": "", "bcc_registered": True,
            }, {"$set": {"tag": player.tag, "last_known_name": player.name}})
            if not linked.matched_count:
                await ctx.send(f"{ERROR_EMOJI} Registration changed. Please try again.", ephemeral=True)
                return
            if isinstance(ctx.author, ipy.Member):
                await ctx.author.add_role(PLAYER_ROLE)
            await ctx.send(f"Linked {player.name} to your existing Elo profile.", ephemeral=True)
            return

        new_player = Player(
            id=str(ctx.user.id),
            user_id=str(ctx.user.id),
            tag=player.tag,
            last_known_name=player.name,
            elo=950,
            highest_elo=950,
            wins=0,
            avg_stars=0,
            avg_destruction=0,
            opponent_avg_stars=0,
            opponent_avg_destruction=0,
            statsUpToDate=True,
            last_cancel=None,
            matches=[],
            registered_at=time.time(),
        )
        await new_player.insert()
        try:
            await ensure_wallet(str(ctx.user.id))
        except FinalError as error:
            await ctx.send(f"{IMPORTANT_EMOJI} Registration saved. Tokens are unavailable: {error}", ephemeral=True)

        if isinstance(ctx.author, ipy.Member):
            await ctx.author.add_role(PLAYER_ROLE)

        elo_select = ipy.StringSelectMenu(
            ipy.StringSelectOption(
                label="Beginner (Default)", value="950",
                description="Rarely/never hit maxed districts in raids."
            ),
            ipy.StringSelectOption(
                label="Intermediate", value="1050",
                description="Can two shot maxed districts raids, but never played tournaments."
            ),
            ipy.StringSelectOption(
                label="Expert", value="1150",
                description="Have played tournaments and can two shot difficult layouts."
            ),
            placeholder="🖱️ Select your starting Elo",
            custom_id="elo_select"
        )

        await ctx.send(self._registration_text(), components=elo_select, ephemeral=True)

    def _registration_text(self) -> str:
        return (f"{SUCCESS_EMOJI} You are now registered in the elo system. Run "
                f"{self.bot.mention_command('match queue')} to start your first match. \n\n"
                f"*You may select a starting Elo based on your skill. Higher Elo "
                f"means harder bases!*")

    @ipy.component_callback("elo_select")
    async def elo_select(self, ctx: ipy.ComponentContext):
        await ctx.defer(edit_origin=True)

        p_doc = await Player.find_one(Player.user_id == str(ctx.author.id))

        queues = await Queue.find_all(fetch_links=True).to_list()
        if any(p_doc in q.players for q in queues):
            locked = "You cannot change your starting Elo after queuing."
        elif await Match.find({"participants.user_id": str(ctx.author.id)}).exists():
            locked = "You cannot change your starting Elo after being in a match."
        elif p_doc.matches:
            locked = "You cannot change your starting Elo after playing a match."
        else:
            locked = None
        score = int(ctx.values[0])
        if not locked and QUEUE_OPERATION_LOCK.shared:
            # A Discord registration menu can outlive a whole BCC search.
            # Conflict on the same player document as game admission.
            saved = await Player.get_pymongo_collection().update_one({
                "_id": p_doc.id, "user_id": str(ctx.author.id), "matches.0": {"$exists": False},
                "bcc_first_entry": {"$exists": False},
            }, {"$set": {"elo": score}, "$max": {"highest_elo": score}})
            if not saved.matched_count:
                locked = "Starting Elo is locked after entering rated play."
        elif not locked:
            p_doc.elo = score
            p_doc.highest_elo = score
            await p_doc.save_changes()

        if locked:
            await ctx.edit_origin(content=f"{self._registration_text()}\n\n{ERROR_EMOJI} {locked}", components=[])
            return

        menu = ctx.message.components[0].components[0]
        for option in menu.options:
            option.default = option.value == ctx.values[0]
        await ctx.edit_origin(content=f"{self._registration_text()}\n\nStarting Elo: `{ctx.values[0]}`",
                              components=ctx.message.components)

    @base.subcommand(sub_cmd_name="profile", sub_cmd_description="To check the profile of a player")
    @ipy.slash_option(
        name="user",
        description="A user registered in the elo system",
        opt_type=ipy.OptionType.USER
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def player_profile(self, ctx: ipy.SlashContext, user: ipy.User = None, hidden: bool = False):
        await ctx.defer(ephemeral=hidden)

        user = ctx.author if not user else user

        player_doc = await Player.find_one(Player.user_id == str(user.id), fetch_links=True)

        if not player_doc:
            if user == ctx.author:
                await ctx.send(f"{ERROR_EMOJI} You are not registered in the elo system, "
                               f"please register using the command `/player register`.", ephemeral=True)
            else:
                await ctx.send(f"{ERROR_EMOJI} {user.mention} is not registered in the elo system.",
                               ephemeral=True)
            return

        player_id = str(user.id)
        elo = player_doc.elo
        total_matches = len(player_doc.matches)
        league = list(LEAGUES.keys())[-1]
        for key, value in LEAGUES.items():
            if value[0] <= elo <= value[1]:
                league = key
                break

        higher_elo_count = await Player.find(Player.elo > elo).count()
        rank = higher_elo_count + 1

        wins = player_doc.wins
        avg_stars = player_doc.avg_stars
        avg_destruction = player_doc.avg_destruction
        opp_avg_stars = player_doc.opponent_avg_stars
        opp_avg_destruction = player_doc.opponent_avg_destruction

        recent = []
        sorted_matches = sorted(player_doc.matches, key=lambda m: int(m.id), reverse=True)
        for match in sorted_matches:
            if len(recent) >= 4:
                break

            if player_id not in match.players:
                continue

            p_stats = match.players[player_id]
            opponent_id = p_stats.opponent

            if opponent_id not in match.players:
                continue
            o_stats = match.players[opponent_id]

            elo_change_str = f"{LOSS_EMOJI}{p_stats.elo_change}"
            if p_stats.elo_change > 0:
                elo_change_str = f"{WIN_EMOJI}+{p_stats.elo_change}"

            match_ts = ipy.Timestamp.fromtimestamp(match.time).format(style=ipy.TimestampStyles.RelativeTime)
            recent.append((opponent_id, f"({elo_change_str}) {match_ts}\n"
                                        f"{p_stats.stars}{STAR_EMOJI} {p_stats.destruction}% - "
                                        f"{o_stats.stars}{STAR_EMOJI} {o_stats.destruction}%\n"))

        guild = await member_guild(ctx)
        opponents = await asyncio.gather(*(guild.fetch_member(opponent_id) for opponent_id, _ in recent))
        recent_matches = "".join(
            f"vs. {mention_user(opponent, opponent_id, mention_type='Player')} {details}"
            for (opponent_id, details), opponent in zip(recent, opponents)
        )
        recent_matches = "No recent matches." if not recent_matches else recent_matches

        rank_str = f"#{rank} in the server"
        winrate = wins / total_matches if total_matches else 0

        try:
            player_account: coc.Player = await self.coc_client.get_player(player_doc.tag)
        except coc.errors.NotFound:
            await ctx.send(f"{ERROR_EMOJI} The player's linked in-game account seems to be invalid, "
                           f"please ask a staff to renew it!", ephemeral=True)

            return
        except coc.errors.HTTPException as error:
            if error.status < 500:
                raise
            player_account = None
        except (aiohttp.ClientError, TimeoutError):
            player_account = None

        player_name = player_account.name if player_account else player_doc.last_known_name or "Unknown"
        player_url = generate_player_link(player_doc.tag)

        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        select_options = [
            ipy.StringSelectOption(label="All Seasons", value="All Seasons"),
            ipy.StringSelectOption(label="Current Season", value="Current Season"),
        ]
        for season_doc in seasons:
            select_options.append(
                ipy.StringSelectOption(
                    label=f"Season {season_doc.season_number}", value=str(season_doc.season_number)
                )
            )

        stats_select = ipy.StringSelectMenu(
            *select_options,
            placeholder="🔍 Select a season",
            custom_id=f"stats_select|{user.id}"
        )

        try:
            available, _ = await wallet_summary(await ensure_wallet(player_id))
            tokens_str = f"{available:,} {TOKEN_EMOJI}"
        except FinalError as error:
            tokens_str = f"Unavailable: {error}"

        embed = ipy.Embed(
            title="**Player Profile**",
            author=profile_author(user),
            description=f"[{player_name} ({player_doc.tag})]({player_url})\n"
                        f"**Elo:** {elo}\n"
                        f"**Highest Elo:** {player_doc.highest_elo}\n"
                        f"**League:** {LEAGUE_EMOJIS[league]} {league}\n"
                        f"**Rank:** {rank_str}\n"
                        f"**Tokens:** {tokens_str}",
            fields=[
                ipy.EmbedField(
                    name="__**Statistics (All Seasons)**__",
                    value=f"**Wins:** {wins}\n"
                          f"**Total Matches:** {total_matches}\n"
                          f"**Winrate:** {winrate * 100:.2f}%\n"
                          f"**Stars:** {avg_stars:.2f}{STAR_EMOJI} - {opp_avg_stars:.2f}{STAR_EMOJI}\n"
                          f"**Destruction:** {avg_destruction:.2f}% - {opp_avg_destruction:.2f}%"
                ),
                ipy.EmbedField(
                    name="__**Recent Matches**__",
                    value=recent_matches
                )
            ],
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color()
        )

        await ctx.send(embed=embed, components=stats_select, ephemeral=hidden)

    @ipy.component_callback(re.compile(r"^stats_select\|\d+$"))
    async def stats_select(self, ctx: ipy.ComponentContext):
        if ctx.author and int(ctx.author.id) != int(ctx.message.interaction.user):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)

            return
        await ctx.defer(edit_origin=True)

        _, player_id = ctx.custom_id.split("|")
        p_doc = await Player.find_one(Player.user_id == player_id, fetch_links=True)

        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        scope, season_start, season_end = interpret_season_string(seasons, ctx.values[0])

        player_matches = get_season_matches(p_doc.matches, season_start, season_end)

        wins = get_wins(player_matches, player_id)
        winrate = get_winrate(player_matches, player_id)
        avg_stars = get_avg_stars(player_matches, player_id)
        avg_destruction = get_avg_destruction(player_matches, player_id)
        opp_avg_stars = get_opponent_avg_stars(player_matches, player_id)
        opp_avg_destruction = get_opponent_avg_destruction(player_matches, player_id)
        total_matches = len(player_matches)

        ctx.message.embeds[0].fields[0] = ipy.EmbedField(
            name=f"__**Statistics ({scope})**__",
            value=f"**Wins:** {wins}\n"
                  f"**Total Matches:** {total_matches}\n"
                  f"**Winrate:** {winrate:.2f}%\n"
                  f"**Stars:** {avg_stars:.2f}{STAR_EMOJI} - {opp_avg_stars:.2f}{STAR_EMOJI}\n"
                  f"**Destruction:** {avg_destruction:.2f}% - {opp_avg_destruction:.2f}%"
        )

        await ctx.edit_origin(embeds=ctx.message.embeds, components=_with_chosen_season(ctx))

    @base.subcommand(sub_cmd_name="matches", sub_cmd_description="View a player's matches, newest first")
    @ipy.slash_option(
        name="user",
        description="Player to view (defaults to you)",
        opt_type=ipy.OptionType.USER,
    )
    @ipy.slash_option(
        name="match_id",
        description="Open at this match instead of the newest",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True,
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def player_matches(self, ctx: ipy.SlashContext, user: ipy.User | ipy.Member | None = None,
                             match_id: str | None = None, hidden: bool = False):
        subject = user or ctx.author
        p_doc = await Player.find_one(Player.user_id == str(subject.id), fetch_links=True)
        sorted_matches = sorted(p_doc.matches, key=lambda m: int(m.id), reverse=True) if p_doc else []
        index = 0 if match_id is None else next(
            (position for position, match in enumerate(sorted_matches) if str(match.id) == match_id), None)
        if match_id is not None and index is None:
            # A recorded match missing from the player's list still opens on its own, as the match search did.
            try:
                embed = await construct_match_embed(self.bot, ctx.guild, match_id, str(subject.id))
            except KeyError:
                await ctx.send(f"{ERROR_EMOJI} The match data is inconsistent and cannot be displayed. "
                               f"Make sure the match actually exists for this player.", ephemeral=True)
                return
            await ctx.send(embed=embed, ephemeral=hidden)
            return

        if not p_doc:
            await ctx.send(f"{ERROR_EMOJI} {subject.mention} is not registered in the elo system.",
                           ephemeral=hidden)

            return

        if not p_doc.matches:
            await ctx.send(f"{ERROR_EMOJI} {subject.mention} has not done any matches.",
                           ephemeral=hidden)

            return

        embed = None
        if index is not None:
            try:
                embed = await construct_match_embed(self.bot, ctx.guild, sorted_matches[index].id, str(subject.id))
            except KeyError:
                pass
        if embed is None:
            await ctx.send(
                f"{ERROR_EMOJI} The match data is inconsistent and cannot be displayed. "
                f"Make sure the match actually exists for this player.",
                ephemeral=True
            )

            return

        action_row = ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=index == 0,
                       custom_id=f"match_left|{subject.id}|{index}"),
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=index == len(sorted_matches) - 1,
                       custom_id=f"match_right|{subject.id}|{index}"),
        )
        await ctx.send(embed=embed, ephemeral=hidden, components=action_row)

    @ipy.component_callback(re.compile(r"^match_right\|\w+\|\d+$"))
    async def match_right_button(self, ctx: ipy.ComponentContext):
        await self._move_match_history(ctx, 1)

    @ipy.component_callback(re.compile(r"^match_left\|\w+\|\d+$"))
    async def match_left_button(self, ctx: ipy.ComponentContext):
        await self._move_match_history(ctx, -1)

    async def _move_match_history(self, ctx: ipy.ComponentContext, step: int) -> None:
        if int(ctx.author.id) != int(ctx.message.interaction.user):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        _, user_id, current_index = ctx.custom_id.split("|")
        p_doc = await Player.find_one(Player.user_id == user_id, fetch_links=True)
        if not p_doc or not p_doc.matches:
            embed = ipy.Embed(title="**Match History**", description="No matches available.", color=embed_color())
            embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
            await ctx.edit_origin(embed=embed, components=[])
            return

        sorted_matches = sorted(p_doc.matches, key=lambda match: int(match.id), reverse=True)
        index = clamp_page(int(current_index) + step + 1, len(sorted_matches)) - 1
        action_row = ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=index == 0,
                       custom_id=f"match_left|{user_id}|{index}"),
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=index == len(sorted_matches) - 1,
                       custom_id=f"match_right|{user_id}|{index}"),
        )
        embed = await construct_match_embed(self.bot, ctx.guild, sorted_matches[index].id, user_id)
        await ctx.edit_origin(embed=embed, components=action_row)

    @create_async_task
    @lock_files("match_id_choices.dict")
    async def fetch_all_match_id_choices(self, guild: ipy.Guild):
        return await publish_match_id_choices(self.bot, guild)

    @ipy.global_autocomplete(option_name="match_id")
    async def match_id_autocomplete(self, ctx: ipy.AutocompleteContext):
        choices = None
        if str(ctx.command.name) == "player":
            subject = ctx.kwargs.get("user") or ctx.author
            choices = self.bot.match_id_choices.get(_option_user_id(subject))
            if choices:
                registered = await Player.get_pymongo_collection().find_one(
                    {"user_id": str(ctx.author.id)}, {"_id": 0, "user_id": 1}
                )
                if registered is None:
                    choices = None
        else:
            stored = self.bot.match_id_choices.get("all")
            if stored:
                await ctx.send(select_match_id_choices(stored, ctx.input_text))
            else:
                await ctx.send(await fallback_global_match_choices(self.bot, ctx.guild, ctx.input_text))
            return

        await ctx.send(select_match_id_choices(choices or [], ctx.input_text))

    @base.subcommand(sub_cmd_name="hitrates", sub_cmd_description="To check hit-rates of a player")
    @ipy.slash_option(
        name="user",
        description="Player to view (defaults to you)",
        opt_type=ipy.OptionType.USER,
    )
    @ipy.slash_option(
        name="season",
        description="The season to check",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def player_hitrates(self, ctx: ipy.SlashContext, user: ipy.User | ipy.Member | None = None,
                              season: str = "All Seasons", hidden: bool = False):
        await ctx.defer(ephemeral=hidden)

        subject = user or ctx.author
        player_id = str(subject.id)
        p_doc = await Player.find_one(Player.user_id == player_id, fetch_links=True)
        if not p_doc:
            await ctx.send(f"{ERROR_EMOJI} The player is not registered in the elo system.",
                           ephemeral=True)

            return

        if not p_doc.matches:
            await ctx.send(f"{ERROR_EMOJI} The player has not played any matches yet.",
                           ephemeral=True)

            return

        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        scope, season_start, season_end = interpret_season_string(seasons, season)

        # p_doc.matches contains RecordedMatch objects
        player_matches = get_season_matches(p_doc.matches, season_start, season_end)

        district_stars = {}
        district_destruction = {}
        district_count = {}

        for match in player_matches:
            if player_id not in match.players:
                continue

            p_stats = match.players[player_id]

            for district, district_data in p_stats.districts.items():
                district_stars.setdefault(district, []).append(district_data.stars)
                district_destruction.setdefault(district, []).append(district_data.destruction)

        for district, stars in district_stars.items():
            district_count[district] = len(stars)

        sorted_keys = sorted(district_stars.keys(), key=lambda k: DISTRICT_ORDER[k])
        hitrates = {}
        for key in sorted_keys:
            hitrates[key] = (f"`{district_count[key]}` → "
                             f"{(sum(district_stars[key]) / len(district_stars[key])):.2f}{STAR_EMOJI} "
                             f"{(sum(district_destruction[key]) / len(district_destruction[key])):.2f}%")

        hitrates_str = ""
        for key, value in hitrates.items():
            hitrates_str += f"{DISTRICT_EMOJI} **{key}**\n{value}\n\n"

        embed = ipy.Embed(
            title="**Hit Rates**",
            author=profile_author(subject),
            description=hitrates_str,
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color()
        )
        embed.add_field(name="**Scope**", value=scope)

        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        select_options = [
            ipy.StringSelectOption(label="All Seasons", value="All Seasons"),
            ipy.StringSelectOption(label="Current Season", value="Current Season"),
        ]
        for season_doc in seasons:
            select_options.append(
                ipy.StringSelectOption(
                    label=f"Season {season_doc.season_number}", value=str(season_doc.season_number)
                )
            )

        hitrates_select = ipy.StringSelectMenu(
            *select_options,
            placeholder="🔍 Select a season",
            custom_id=f"hitrates_select|{player_id}"
        )

        await ctx.send(embed=embed, components=hitrates_select, ephemeral=hidden)

    @ipy.component_callback(re.compile(r"^hitrates_select\|\d+$"))
    async def hitrates_select(self, ctx: ipy.ComponentContext):
        if ctx.author and int(ctx.author.id) != int(ctx.message.interaction.user):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)

            return
        await ctx.defer(edit_origin=True)

        _, player_id = ctx.custom_id.split("|")
        p_doc = await Player.find_one(Player.user_id == player_id, fetch_links=True)

        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        scope, season_start, season_end = interpret_season_string(seasons, ctx.values[0])

        player_matches = get_season_matches(p_doc.matches, season_start, season_end)

        district_stars = {}
        district_destruction = {}
        district_count = {}

        for match in player_matches:
            if player_id not in match.players:
                continue

            p_stats = match.players[player_id]

            for district, district_data in p_stats.districts.items():
                district_stars.setdefault(district, []).append(district_data.stars)
                district_destruction.setdefault(district, []).append(district_data.destruction)

        for district, stars in district_stars.items():
            district_count[district] = len(stars)

        sorted_keys = sorted(district_stars.keys(), key=lambda k: DISTRICT_ORDER[k])
        hitrates = {}
        for key in sorted_keys:
            hitrates[key] = (f"{(sum(district_stars[key]) / len(district_stars[key])):.2f}{STAR_EMOJI} "
                             f"{(sum(district_destruction[key]) / len(district_destruction[key])):.2f}%\n"
                             f"Total hits: `{district_count[key]}`")

        hitrates_str = ""
        for key, value in hitrates.items():
            hitrates_str += f"{DISTRICT_EMOJI} **{key}**\n{value}\n\n"

        ctx.message.embeds[0].description = hitrates_str or "No hits in this season."
        ctx.message.embeds[0].fields[0].value = scope

        await ctx.edit_origin(embeds=ctx.message.embeds, components=_with_chosen_season(ctx))

    @ipy.modal_callback("elo_registration_modal")
    async def elo_registration_modal(self, ctx: ipy.ModalContext):
        await self.player_register(ctx)

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Player commands loaded")

        if int(self.bot.user.id) == BOT_ID:
            guild = await self.bot.fetch_guild(MAIN_GUILD)
            snapshot = await self.fetch_all_match_id_choices(guild)
            await hydrate_match_id_choice_names(self.bot, snapshot)
