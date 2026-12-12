import math
import re

import interactions as ipy
from pymongo.errors import PyMongoError

import elo_bot.extensions.base.groups as groups
from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.game import DISTRICT_CHOICES
from elo_bot.config.presentation import (
    FOOTER_TEXT,
    LB_ENTRIES_PER_PAGE,
)
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout
from elo_bot.discord.interactions import reply_privately
from elo_bot.discord.pagination import (
    InvalidPageError, build_offset_pager, build_page_jump_modal, clamp_page_offset, parse_page_number,
)
from elo_bot.extensions.base.groups import BASE_QUALITY_CHOICES
from elo_bot.features.bases.layouts.queries import MIN_RANKED_BASE_DEFENSES, sort_bases
from elo_bot.features.bases.layouts.ui import _parse_base_lb_title, construct_base_leaderboard_string


_DISTRICTS = ("Capital Peak", "Wizard Valley", "Barbarian Camp", "Balloon Lagoon", "Builder's Workshop",
              "Dragon Cliffs", "Golem Quarry", "Skeleton Park", "Goblin Mines")
_QUALITIES = ("Average", "Good", "Great", "Excellent")
_METRICS = ("Hitrate", "Elo")


def _base_leaderboard_selects(district: str, quality: str, metric: str) -> list[ipy.ActionRow]:
    return [
        ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=name, value=name, default=name == district) for name in _DISTRICTS),
            placeholder="📊 Select the district type",
            custom_id="district_type_select",
        )),
        ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=name, value=name, default=name == quality) for name in _QUALITIES),
            placeholder="🏷️ Select the base quality",
            custom_id="base_quality_select",
        )),
        ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=name, value=name, default=name == metric) for name in _METRICS),
            placeholder="📈 Select a ranking metric",
            custom_id="base_lb_metric",
        )),
    ]


def _selection(message: ipy.Message) -> tuple[str, str, str]:
    selected = {menu.custom_id: option.value for row in message.components or []
                if isinstance(row, ipy.ActionRow) for menu in row.components if isinstance(menu, ipy.StringSelectMenu)
                for option in menu.options if option.default}
    if "base_lb_metric" in selected:
        return selected["district_type_select"], selected["base_quality_select"], selected["base_lb_metric"]
    district, quality = _parse_base_lb_title(message.embeds[0].title)
    return district, quality, "Hitrate"


async def _check_owner(ctx: ipy.ComponentContext | ipy.ModalContext) -> bool:
    if ctx.message is None:
        await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
        return False
    interaction = ctx.message.interaction or getattr(ctx.message, "interaction_metadata", None)
    user = getattr(interaction, "user", None)
    if not user or str(getattr(user, "id", user)) != str(ctx.author.id):
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
        return False
    return True


class BaseLeaderboardCommands:
    base = groups.base

    @base.subcommand(sub_cmd_name="leaderboard", sub_cmd_description="Rank bases by Hitrate or Base Elo")
    @ipy.slash_option(
        name="district",
        description="Choose a district",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES,
        required=True
    )
    @ipy.slash_option(
        name="quality",
        description="Filter by base quality",
        opt_type=ipy.OptionType.STRING,
        choices=BASE_QUALITY_CHOICES,
        required=False
    )
    @ipy.slash_option(
        name="metric", description="Rank by Hitrate (default) or Base Elo", opt_type=ipy.OptionType.STRING,
        choices=[ipy.SlashCommandChoice(name=value, value=value) for value in _METRICS],
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def base_leaderboard(self, ctx: ipy.SlashContext, district: str, quality: str = "Excellent",
                               hidden: bool = False, metric: str = "Hitrate"):
        await ctx.defer(ephemeral=hidden)
        embed, controls = await self._leaderboard_page(district, quality, metric)
        await ctx.send(embed=embed, components=controls, ephemeral=hidden)

    async def _leaderboard_page(
            self, district: str, quality: str, metric: str, *, offset: int = 0, page: str | None = None,
    ) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
        snapshot = None
        if metric == "Elo":
            try:
                snapshot = await self._base_ratings.load()
            except PyMongoError:
                bases = []
                empty = "Base Elo is temporarily unavailable. Try again or select Hitrate."
            else:
                bases = snapshot.leaderboard(district, quality)
                empty = f"No bases have {MIN_RANKED_BASE_DEFENSES} distinct attackers yet."
        else:
            bases = await sort_bases(BaseLayout.find(BaseLayout.district == district, BaseLayout.quality == quality))
            empty = "Not enough data."
        if page is not None:
            number = parse_page_number(page, math.ceil(len(bases) / LB_ENTRIES_PER_PAGE))
            offset = (number - 1) * LB_ENTRIES_PER_PAGE
        offset = clamp_page_offset(offset, len(bases), LB_ENTRIES_PER_PAGE)
        content = await construct_base_leaderboard_string(self.bot, bases, offset) or empty
        if snapshot and snapshot.stale:
            content = f"Cached ratings from <t:{snapshot.built_at}:R>.\n\n{content}"
        embed = ipy.Embed(
            title=f"**Best {district} Bases ({quality}) · {metric}**",
            description=content, footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color(),
        )
        return embed, [
            *_base_leaderboard_selects(district, quality, metric),
            build_offset_pager("base_lb", offset, len(bases), LB_ENTRIES_PER_PAGE),
        ]

    async def _update_board(
            self, ctx: ipy.ComponentContext | ipy.ModalContext, *, district: str | None = None,
            quality: str | None = None, metric: str | None = None, offset: int = 0, page: str | None = None,
    ) -> None:
        if not await _check_owner(ctx):
            return
        await ctx.defer(edit_origin=True)
        old_district, old_quality, old_metric = _selection(ctx.message)
        try:
            embed, controls = await self._leaderboard_page(
                district or old_district, quality or old_quality, metric or old_metric, offset=offset, page=page,
            )
        except InvalidPageError as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            return
        if isinstance(ctx, ipy.ModalContext):
            await ctx.edit("@original", embeds=[embed], components=controls)
        else:
            await ctx.edit_origin(embeds=[embed], components=controls)

    @ipy.component_callback(re.compile(r"base_lb_right\|.*"))
    async def base_lb_right_button(self, ctx: ipy.ComponentContext):
        await self._update_board(ctx, offset=int(ctx.custom_id.split("|")[1]))

    @ipy.component_callback(re.compile(r"base_lb_left\|.*"))
    async def base_lb_left_button(self, ctx: ipy.ComponentContext):
        await self._update_board(ctx, offset=int(ctx.custom_id.split("|")[1]))

    @ipy.component_callback("district_type_select")
    async def district_type_select(self, ctx: ipy.ComponentContext):
        await self._update_board(ctx, district=ctx.values[0])

    @ipy.component_callback("base_quality_select")
    async def base_quality_select(self, ctx: ipy.ComponentContext):
        await self._update_board(ctx, quality=ctx.values[0])

    @ipy.component_callback("base_lb_metric")
    async def base_lb_metric(self, ctx: ipy.ComponentContext):
        await self._update_board(ctx, metric=ctx.values[0])

    @ipy.component_callback("base_lb_page")
    async def base_lb_page_button(self, ctx: ipy.ComponentContext):
        if await _check_owner(ctx):
            await ctx.send_modal(build_page_jump_modal("base_lb_page_modal"))

    @ipy.modal_callback("base_lb_page_modal")
    async def base_lb_page_modal(self, ctx: ipy.ModalContext, **response):
        await self._update_board(ctx, page=response["page"])
