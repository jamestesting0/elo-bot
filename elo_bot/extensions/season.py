import difflib
import logging
import re
from datetime import datetime
from hashlib import sha256
from time import time as unix_time
from typing import assert_never

import interactions as ipy
from beanie import PydanticObjectId
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import GUILD_IDS, LVL1_ROLES
from elo_bot.core.finals import FinalError
from elo_bot.core.parsing import extract_integer
from elo_bot.db import Player, PlayerSeasonData, Season
from elo_bot.discord.interactions import confirm_prompt, reply_privately
from elo_bot.discord.pagination import InvalidPageError, build_page_jump_modal, parse_page_number
from elo_bot.features.finals.persistence import transaction
from elo_bot.features.players.data_boundary import PLAYER_DATA_BOUNDARY, PlayerDataReset
from elo_bot.features.seasons.presentation import stats_controls, stats_embed
from elo_bot.features.seasons.selection import SeasonWindowRow
from elo_bot.features.seasons.stats import SeasonStatsError, SeasonWindow, season_windows
from elo_bot.features.seasons.stats_data import load_season_stats


_stats_logger = logging.getLogger(__name__)


class SeasonCommands(ipy.Extension):
    def __init__(self, bot):
        self.bot: ipy.Client = bot

    base = ipy.SlashCommand(name="season", description="", scopes=GUILD_IDS)

    async def _stats_windows(self) -> list[SeasonWindow]:
        read_time = int(unix_time())
        seasons = await Season.find_all().sort("-season_number").to_list()
        return season_windows(seasons, read_time)

    async def _stats_embed(self, window: SeasonWindow) -> ipy.Embed:
        stats = await load_season_stats(window)
        return stats_embed(window, stats)

    @base.subcommand(sub_cmd_name="stats", sub_cmd_description="View activity of each season")
    @ipy.slash_option(
        name="hidden", description="Make the bot response hidden or not", opt_type=ipy.OptionType.BOOLEAN,
    )
    async def season_stats(self, ctx: ipy.SlashContext, hidden: bool = False) -> None:
        await ctx.defer(ephemeral=hidden)
        try:
            windows = await self._stats_windows()
            embed = await self._stats_embed(windows[0])
        except (PyMongoError, SeasonStatsError):
            _stats_logger.exception("Unable to load initial season stats")
            await ctx.send(f"{ERROR_EMOJI} Unable to load season stats. Please try again.", ephemeral=hidden)
            return
        await ctx.send(embed=embed, components=stats_controls(windows, 0), ephemeral=hidden,
                       allowed_mentions=ipy.AllowedMentions.none())

    async def _stats_error(self, ctx: ipy.ComponentContext | ipy.ModalContext, message: str) -> None:
        await reply_privately(ctx, f"{ERROR_EMOJI} {message}")

    async def _stats_source(self, ctx: ipy.ComponentContext | ipy.ModalContext) -> str | None:
        message = ctx.message
        if message is None or message.interaction is None:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return None
        if str(message.interaction.user.id) != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return None
        key = ctx.custom_id.partition("|")[2]
        valid_key = re.fullmatch(r"current|[0-9]+", key)
        title = f"**{SeasonWindow(key, None, 0).label} Stats**"
        if (not valid_key or not message.embeds or message.embeds[0].title != title
                or not message.components or len(message.components[0].components) < 2
                or message.components[0].components[1].custom_id != f"season_stats_page|{key}"):
            await ctx.send(f"{ERROR_EMOJI} This page has changed. Use its current controls.", ephemeral=True)
            return None
        return key

    async def _stats_update(self, ctx: ipy.ComponentContext | ipy.ModalContext, page: str | None = None) -> None:
        key = await self._stats_source(ctx)
        if key is None:
            return
        await ctx.defer(edit_origin=True)
        try:
            windows = await self._stats_windows()
            index = next((i for i, window in enumerate(windows) if window.key == key), None)
            if index is None:
                raise SeasonStatsError("The season is no longer available.")
            if page is not None:
                old_total = ctx.message.components[0].components[1].label.rsplit("/", 1)[-1]
                if old_total != str(len(windows)):
                    raise SeasonStatsError("The season list changed. Open the page selector again.")
                index = parse_page_number(page, len(windows)) - 1
            else:
                index += -1 if ctx.custom_id.startswith("season_stats_left|") else 1
                if not 0 <= index < len(windows):
                    raise SeasonStatsError("No season is available in that direction.")
            embed = await self._stats_embed(windows[index])
            components = stats_controls(windows, index)
        except (InvalidPageError, SeasonStatsError) as error:
            await self._stats_error(ctx, str(error))
            return
        except PyMongoError:
            _stats_logger.exception("Unable to load season stats page")
            await self._stats_error(ctx, "Unable to load season stats. Please try again.")
            return
        try:
            match ctx:
                case ipy.ModalContext():
                    await ctx.edit(ctx.message, embed=embed, components=components,
                                   allowed_mentions=ipy.AllowedMentions.none())
                case ipy.ComponentContext():
                    await ctx.edit_origin(embed=embed, components=components,
                                          allowed_mentions=ipy.AllowedMentions.none())
                case unreachable:
                    assert_never(unreachable)
        except ipy.errors.HTTPException:
            _stats_logger.exception("Unable to publish season stats page")
            await self._stats_error(ctx, "Unable to update the season stats message. Please try again.")

    @ipy.component_callback(re.compile(r"^season_stats_(left|right)\|(current|[0-9]+)$"))
    async def season_stats_navigation(self, ctx: ipy.ComponentContext) -> None:
        await self._stats_update(ctx)

    @ipy.component_callback(re.compile(r"^season_stats_page\|(current|[0-9]+)$"))
    async def season_stats_page_button(self, ctx: ipy.ComponentContext) -> None:
        key = await self._stats_source(ctx)
        if key is not None:
            await ctx.send_modal(build_page_jump_modal(f"season_stats_page_modal|{key}"))

    @ipy.modal_callback(re.compile(r"^season_stats_page_modal\|(current|[0-9]+)$"))
    async def season_stats_page_modal(self, ctx: ipy.ModalContext, **response: str) -> None:
        await self._stats_update(ctx, response.get("page", ""))

    @staticmethod
    async def _latest_season_number() -> int:
        """The last archived season's number, or 0 before the first reset."""
        latest = await Season.find_all().sort("-season_number").first_or_none()
        return latest.season_number if latest else 0

    @base.subcommand(sub_cmd_name="reset", sub_cmd_description="Reset the season")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="start_date",
        description="Discord/Unix timestamp of the start date",
        opt_type=ipy.OptionType.STRING,
        required=False
    )
    @ipy.slash_option(
        name="end_date",
        description="Discord/Unix timestamp of the end date",
        opt_type=ipy.OptionType.STRING,
        required=False
    )
    async def season_reset(self, ctx: ipy.SlashContext, start_date: str = None, end_date: str = None):
        # The confirmation resets the season that was ongoing when it opened, never the one after it.
        opened_after = await self._latest_season_number()
        used = await confirm_prompt(
            ctx, "Are you sure that you would like to **reset** the season? Every player's Elo is soft-reset "
                 "and the season is archived.\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            return

        async def report(outcome: str) -> None:
            await used.edit_origin(content=outcome, components=[])

        # A replay of the same Discord interaction can only find or create this one archive.
        archive_id = PydanticObjectId(sha256(f"season-reset:{ctx.id}".encode()).digest()[:12])
        now = int(datetime.now().timestamp())

        async def reset_ratings(session: AsyncClientSession) -> tuple[int | None, str | None]:
            archived = await Season.get(archive_id, session=session)
            if archived is not None:
                return archived.season_number, None

            last_season = await Season.find_all(session=session).sort("-season_number").first_or_none()
            if (last_season.season_number if last_season else 0) != opened_after:
                return None, "The season was already reset after this confirmation opened. Nothing was reset."
            start = extract_integer(start_date or (last_season.end if last_season else now))
            end = extract_integer(end_date or now)
            if not start or not end:
                return None, "The timestamps you provided are not valid."
            if start > 32536799999 or end > 32536799999:
                return None, "The given timestamps are out of range."

            players = await Player.find_all(session=session).to_list()
            original_ratings = [PlayerSeasonData(player_id=player.user_id, elo=player.elo) for player in players]
            for player in players:
                if player.elo > 1300:
                    anchor = 1250
                elif player.highest_elo >= 1200:
                    anchor = 1150
                elif player.highest_elo > 1150:
                    anchor = 1050
                else:
                    anchor = 950
                while player.elo < anchor and anchor > 950:
                    anchor -= 100

                new_elo = player.elo
                if player.elo > anchor:
                    new_elo = min(int(anchor + (player.elo - anchor) * 0.6), player.elo, 1400)
                new_elo = max(new_elo, 950)
                if new_elo != player.elo:
                    player.elo = new_elo
                    await player.save_changes(session=session)

            season_number = last_season.season_number + 1 if last_season else 1
            await Season(id=archive_id, season_number=season_number, start=start, end=end,
                         players=original_ratings).insert(session=session)
            return season_number, None

        try:
            async with PLAYER_DATA_BOUNDARY.reset():
                try:
                    new_season_number, error = await transaction(reset_ratings)
                except FinalError:
                    await report(f"{ERROR_EMOJI} Season reset requires a transaction-capable database. "
                                   "No ratings were reset.")
                    return
                except PyMongoError as failure:
                    uncertain = failure.has_error_label("UnknownTransactionCommitResult")
                    if not uncertain and not isinstance(failure, DuplicateKeyError):
                        raise
                    try:
                        collection = Season.get_pymongo_collection().with_options(read_concern=ReadConcern("majority"))
                        archived = await collection.find_one({"_id": archive_id}, {"season_number": 1})
                    except PyMongoError:
                        logging.exception("Unable to verify the season reset archive %s", archive_id)
                        archived = None
                    if archived is None:
                        if not uncertain:
                            raise
                        await report(f"{IMPORTANT_EMOJI} The season reset could not be verified. "
                                       "Check the latest season archive before trying again.")
                        return
                    new_season_number, error = archived["season_number"], None

                if error:
                    await report(f"{ERROR_EMOJI} {error}")
                    return

                # Cache and interaction I/O must never repeat with the Mongo transaction body.
                message = (f"{SUCCESS_EMOJI} All player's elo has been reset and "
                           f"season {new_season_number} is recorded!")
                leaderboard_ext = self.bot.get_ext("LeaderboardCommands")
                if leaderboard_ext:
                    try:
                        await leaderboard_ext.refresh_cache()
                    except PyMongoError:
                        logging.exception("Season %s committed but its leaderboard cache refresh failed",
                                          new_season_number)
                        message += f"\n{IMPORTANT_EMOJI} The leaderboard could not be refreshed."
            embeds = self.bot.get_ext("EmbedCommands")
            if embeds and not await embeds.information.refresh(force=True):
                message += f"\n{IMPORTANT_EMOJI} Elo Information could not be updated. The bot will retry."
            await report(message)
        except PlayerDataReset as error:
            await report(f"{ERROR_EMOJI} {error}")

    @ipy.global_autocomplete(option_name="season")
    async def season_autocomplete(self, ctx: ipy.AutocompleteContext):
        seasons = await Season.find_all().sort("season_number").project(SeasonWindowRow).to_list()
        choices = {}
        leaderboard_type = ctx.kwargs.get("lb_type", "Elo") if str(ctx.command.name) == "leaderboard" else None
        if leaderboard_type not in {"Elo", "Elo Reversed", "Highest Elo", "Tokens"}:
            choices["all seasons"] = {"name": "All Seasons", "value": "All Seasons"}
        choices["current"] = {"name": "Current Season", "value": "Current Season"}

        if leaderboard_type not in {"Highest Elo", "Tokens"}:
            for season in seasons:
                choices[f"season {season.season_number}"] = {
                    "name": f"Season {season.season_number}", "value": season.season_number
                }

        user_input = ctx.input_text
        if not user_input:
            return await ctx.send(list(choices.values())[:25])

        returns = difflib.get_close_matches(
            user_input.lower(),
            choices.keys(),
            n=25,
            cutoff=0.10,
        )

        results = []
        for item in returns:
            results.append(choices[str(item)])

        await ctx.send(results)

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Season commands loaded")
