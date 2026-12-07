import re

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from bson.errors import InvalidId
from interactions import OptionType, SlashContext, slash_option

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.core.finals import FinalError
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.discord.members import fetch_member_otherwise_user, member_guild
from elo_bot.discord.mentions import fetch_members, member_usernames
from elo_bot.discord.files import memory_file
from elo_bot.discord.interactions import reply_privately
from elo_bot.extensions.final.checks import final_action
from elo_bot.extensions.final.groups import bracket_group, final
from elo_bot.features.finals.bracket_ui import bracket_controls, bracket_embed, match_view
from elo_bot.features.finals.labels import final_player_link, pairing_activity
from elo_bot.features.finals.predictions import submitted_predictions
from elo_bot.features.finals.profile_ui import profile_view
from elo_bot.features.finals.rendering import render_bracket, render_scoreboard
from elo_bot.features.finals.scoreboard import scoreboard_members
from elo_bot.features.finals.result_ui import result_embed
from elo_bot.features.finals.stream_links import finished_match_stream_url
from elo_bot.features.matches.messages import with_watch_button


class Views:
    final = final
    bracket_group = bracket_group

    @final.subcommand(sub_cmd_name="profile", sub_cmd_description="Show a player's Final statistics")
    @slash_option(name="player", description="Player", opt_type=OptionType.USER)
    @slash_option(name="final_season", description="Final season", opt_type=OptionType.INTEGER, autocomplete=True)
    @slash_option(name="hidden", description="Only show this to you", opt_type=OptionType.BOOLEAN)
    @final_action
    async def final_profile(self, ctx: SlashContext, player: ipy.User = None, final_season: int = None,
                            hidden: bool = False):
        await ctx.defer(ephemeral=hidden)
        edition = await self._edition(ctx, final_season)
        guild = await member_guild(ctx)
        embed, controls = await profile_view(edition, player or ctx.author, str(ctx.author.id), guild=guild)
        await ctx.send(embed=embed, components=controls)

    @ipy.component_callback(re.compile(r"^finalprofile(?:refresh)?\|.+$"))
    @final_action
    async def final_profile_navigation(self, ctx: ipy.ComponentContext):
        parts = ctx.custom_id.split("|")
        if parts[1] != str(ctx.author.id):
            raise FinalError("You cannot interact with another user's components.")
        await ctx.defer(edit_origin=True)
        season = int(parts[3]) if parts[0] == "finalprofilerefresh" else int(ctx.values[0])
        try:
            edition = await self._edition(ctx, season)
            guild = await member_guild(ctx)
            user = await fetch_member_otherwise_user(guild, self.bot, parts[2])
            if user is None:
                raise FinalError("This player is unavailable.")
        except FinalError as error:
            # final_action would replace the deferred profile with the error; the profile stays usable instead.
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            return
        embed, controls = await profile_view(edition, user, parts[1], guild=guild)
        await ctx.edit_origin(embed=embed, components=controls)

    @bracket_group.subcommand(sub_cmd_name="view", sub_cmd_description="View the saved Final bracket")
    @slash_option(name="final_season", description="Final season", opt_type=OptionType.INTEGER, autocomplete=True)
    @slash_option(name="hidden", description="Only show this to you", opt_type=OptionType.BOOLEAN)
    @final_action
    async def final_bracket_view(self, ctx: SlashContext, final_season: int = None, hidden: bool = False):
        await ctx.defer(ephemeral=hidden)
        edition = await self._edition(ctx, final_season)
        user_ids = set(edition.entrant_ids)
        guild = await member_guild(ctx)
        members = await fetch_members(guild, user_ids)
        names = {user: final_player_link(edition, user, member) for user, member in members.items()}
        activity = await pairing_activity(edition)
        embed = bracket_embed(edition, names, await submitted_predictions(edition), activity)
        controls = await bracket_controls(edition, activity)
        if not edition.nodes:
            await ctx.send(embed=embed, components=controls)
            return
        try:
            rendered = await anyio.to_thread.run_sync(render_bracket, edition, None, None, member_usernames(members))
        except FinalError as error:
            embed.add_field(name="**Image**", value=str(error))
            await ctx.send(embed=embed, components=controls)
            return
        embed.set_image(url="attachment://bracket.png")
        await ctx.send(embed=embed, components=controls, file=memory_file(rendered, "bracket.png"))

    # Brackets of Finals that ended before this select was renamed keep their `finalresult` custom ID.
    @ipy.component_callback(re.compile(r"^final(?:match|result)\|.+$"))
    @final_action
    async def final_match_select(self, ctx: ipy.ComponentContext):
        await ctx.defer(ephemeral=True)
        try:
            final_id = PydanticObjectId(ctx.custom_id.split("|")[1])
        except InvalidId as error:
            raise FinalError("This Final is unavailable.") from error
        edition = await EloFinal.get(final_id)
        if edition is None:
            raise FinalError("This Final is unavailable.")
        await self._access(ctx, edition)
        node = edition.nodes.get(ctx.values[0])
        if node is None or node.bye or not all(node.contestants):
            raise FinalError("This match is unavailable. Use `/final bracket view`.")
        guild = await member_guild(ctx)
        if not node.winner:
            embed, controls, matchup_file = await match_view(edition, node, guild)
            try:
                await ctx.send(embed=embed, components=controls, file=matchup_file, ephemeral=True)
            finally:
                if matchup_file is not None:
                    matchup_file.file.close()
            return
        result = await FinalMatchResult.get(node.result_id) if node.result_id else None
        if result is None:
            raise FinalError("This match result is unavailable.")
        members, avatars = await scoreboard_members(guild, result.snapshot.contestants,
                                                    with_avatars=result.snapshot.outcome == "Played")
        names = {user: final_player_link(edition, user, member) for user, member in members.items()}
        rendered = None
        image_error = None
        if result.snapshot.outcome == "Played":
            try:
                rendered = await anyio.to_thread.run_sync(render_scoreboard, edition, result.snapshot, avatars,
                                                          member_usernames(members))
            except FinalError as error:
                image_error = str(error)
        embed = result_embed(edition, result, names, scoreboard=rendered is not None)
        controls = with_watch_button([], await finished_match_stream_url(self.bot, edition, result))
        if rendered is None:
            if image_error:
                embed.add_field(name="**Image**", value=image_error)
            await ctx.send(embed=embed, components=controls, ephemeral=True)
            return
        embed.set_image(url="attachment://scoreboard.png")
        await ctx.send(embed=embed, components=controls, file=memory_file(rendered, "scoreboard.png"), ephemeral=True)
