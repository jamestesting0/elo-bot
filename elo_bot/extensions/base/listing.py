import re

import interactions as ipy
from pymongo.errors import PyMongoError

import elo_bot.extensions.base.groups as groups
from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.game import DISTRICT_CHOICES
from elo_bot.config.ids import (
    LVL1_ROLES,
    LVL3_ROLES,
    WHITELISTED_STAFFS,
)
from elo_bot.db import BaseLayout
from elo_bot.discord.checks import has_any, has_any_id
from elo_bot.discord.embeds import embed_color
from elo_bot.discord.members import member_guild
from elo_bot.discord.interactions import reply_privately
from elo_bot.discord.pagination import (
    InvalidPageError, build_page_jump_modal, clamp_page, parse_page_number,
)
from elo_bot.extensions.base.groups import BASE_QUALITY_CHOICES
from elo_bot.features.bases.layouts.list_view import (
    BaseListPayload, BaseListState, base_defense_components, base_list_card, defense_page_count, displayed_base_link,
)
from elo_bot.features.bases.layouts.queries import (
    DEFAULT_BASE_LIST_SORT, ELO_SORTS, BaseExtractionAutocompleteRow, _one_listed_base, locate_base, visible_bases,
)
from elo_bot.features.bases.layouts.ratings import RatingSnapshot
from elo_bot.features.bases.layouts.ui import (
    BASE_LIST_SORTS,
    _build_base_list_components,
    _parse_base_list_id,
    _parse_base_list_state,
    base_embed_names,
    construct_base_embed,
    send_base_choices,
)


def _owns_base_list(ctx: ipy.ComponentContext | ipy.ModalContext) -> bool:
    interaction = ctx.message.interaction or getattr(ctx.message, "interaction_metadata", None)
    return bool(ctx.author and interaction and int(ctx.author.id) == int(interaction.user))


class BaseListCommands:
    base = groups.base

    async def _list_ratings(self) -> RatingSnapshot | None:
        try:
            return await self._base_ratings.load()
        except PyMongoError:
            return None

    async def _base_list_payload(
            self, ctx: ipy.SlashContext | ipy.ComponentContext | ipy.ModalContext,
            base: BaseLayout, state: BaseListState, *, defense_page: int = 0,
            snapshot: RatingSnapshot | None = None,
    ) -> BaseListPayload:
        rows = _build_base_list_components(
            state.district, state.index, state.embed_type, state.quality, state.builder_id, state.total, state.sort,
        )
        message = ctx.message if isinstance(ctx, (ipy.ComponentContext, ipy.ModalContext)) else None
        has_card = message and any(isinstance(item, ipy.ContainerComponent) for item in message.components or [])
        guild = await member_guild(ctx)
        if state.embed_type == "Defense Log":
            components = await base_defense_components(guild, base, defense_page)
        else:
            names = await base_embed_names(guild, base, state.embed_type)
            if base.records and state.sort not in ELO_SORTS:
                snapshot = await self._list_ratings()
            rating = snapshot.ratings.get(base.id) if snapshot else None
            embed = construct_base_embed(base, state.embed_type, names=names, rating=rating)
            if base.records and snapshot is None:
                embed.fields[-1].value += "\nBase Elo is temporarily unavailable."
            elif rating and snapshot.stale:
                embed.fields[-1].value += f"\nCached rating from <t:{snapshot.built_at}:R>."
            if not has_card:
                return {"embed": embed, "components": [*rows]}
            components = [base_list_card(embed, base.image_url)]

        payload: BaseListPayload = {"components": [*components, *rows], "allowed_mentions": ipy.AllowedMentions.none()}
        if message and message.embeds:
            payload["embeds"] = []
        return payload

    @base.subcommand(sub_cmd_name="view", sub_cmd_description="Browse bases or open one by link or ID")
    @ipy.check(has_any(ipy.has_any_role(*LVL3_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    @ipy.slash_option(
        name="base", description="Choose a base or paste its link or ID", opt_type=ipy.OptionType.STRING,
        autocomplete=True,
    )
    @ipy.slash_option(
        name="district",
        description="Filter by district",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES
    )
    @ipy.slash_option(
        name="quality",
        description="The quality of the base",
        opt_type=ipy.OptionType.STRING,
        choices=BASE_QUALITY_CHOICES
    )
    @ipy.slash_option(
        name="builder",
        description="The builder of the base",
        opt_type=ipy.OptionType.USER
    )
    @ipy.slash_option(
        name="sort",
        description="The order of the bases",
        opt_type=ipy.OptionType.STRING,
        choices=[ipy.SlashCommandChoice(name=label, value=value) for value, label in BASE_LIST_SORTS.items()]
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def base_view(self, ctx: ipy.SlashContext, base: str | None = None, district: str = "Any",
                        quality: str = "Any", builder: ipy.User | None = None, sort: str = DEFAULT_BASE_LIST_SORT,
                        hidden: bool = True):
        await ctx.defer(ephemeral=hidden)
        if not ctx.author.has_any_role(LVL1_ROLES) and str(ctx.author.id) != str(self.bot.owner.id):
            builder = ctx.author
        builder_id = str(builder.id) if builder else "Any"
        query = await visible_bases(self.bot, ctx.author, district, quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        if base:
            selected, index, total = await locate_base(query, base.strip(), sort, snapshot=snapshot)
        else:
            index = 0
            selected, total = await _one_listed_base(query, index, sort, snapshot=snapshot)
        if selected is None:
            await ctx.send(f"{ERROR_EMOJI} No matching bases found.", ephemeral=hidden)
            return
        state = BaseListState(district, index, "Performance", quality, builder_id, sort, total)
        await ctx.send(ephemeral=hidden, **await self._base_list_payload(ctx, selected, state, snapshot=snapshot))

    @base_view.autocomplete(option_name="base")
    async def base_view_autocomplete(self, ctx: ipy.AutocompleteContext):
        builder = ctx.kwargs.get("builder")
        query = await visible_bases(
            self.bot, ctx.author, ctx.kwargs.get("district", "Any"), ctx.kwargs.get("quality", "Any"),
            str(getattr(builder, "id", builder)) if builder else "Any",
        )
        bases = await query.sort("_id").project(BaseExtractionAutocompleteRow).to_list()
        await send_base_choices(self.bot, ctx, bases)

    @ipy.component_callback(re.compile(r"^base_right\|.*\|\d+\|.*\|.*$"))
    async def base_right_button(self, ctx: ipy.ComponentContext):
        await self._move_base_list(ctx, 1)

    @ipy.component_callback(re.compile(r"^base_left\|.*\|\d+\|.*$"))
    async def base_left_button(self, ctx: ipy.ComponentContext):
        await self._move_base_list(ctx, -1)

    async def _move_base_list(self, ctx: ipy.ComponentContext, step: int) -> None:
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        district, index, embed_type, base_quality, builder_id, sort = _parse_base_list_id(ctx.custom_id)
        index += step
        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, index, sort, snapshot=snapshot)
        if total == 0:
            text = "No matching bases remain."
            if any(isinstance(item, ipy.ContainerComponent) for item in ctx.message.components or []):
                card = ipy.ContainerComponent(ipy.TextDisplayComponent(text), accent_color=embed_color())
                await ctx.edit_origin(components=[card])
            else:
                await ctx.edit_origin(embed=ipy.Embed(description=text, color=embed_color()), components=[])
            return

        valid_index = clamp_page(index + 1, total) - 1
        if valid_index != index:
            index = valid_index
            base, total = await _one_listed_base(query, index, sort, total=total, snapshot=snapshot)
        if base is None:
            await reply_privately(ctx, f"{ERROR_EMOJI} This page no longer exists.")
            return

        state = BaseListState(district, index, embed_type, base_quality, builder_id, sort, total)
        await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    @ipy.component_callback(re.compile(r"^base_defense\|[^|]+\|[0-9]+\|(newer|older|jump)$"))
    async def base_defense_page(self, ctx: ipy.ComponentContext):
        await self._navigate_defenses(ctx)

    @ipy.modal_callback(re.compile(r"^base_defense_modal\|[^|]+\|[0-9]+\|jump$"))
    async def base_defense_modal(self, ctx: ipy.ModalContext, **response):
        await self._navigate_defenses(ctx, response.get("page", ""))

    async def _navigate_defenses(
            self, ctx: ipy.ComponentContext | ipy.ModalContext, page_number: str | None = None,
    ) -> None:
        if ctx.message is None:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        if page_number is None and ctx.custom_id.endswith("|jump"):
            await ctx.send_modal(build_page_jump_modal(ctx.custom_id.replace("base_defense|", "base_defense_modal|", 1)))
            return
        await ctx.defer(edit_origin=True)

        _, base_id, page, _ = ctx.custom_id.split("|")
        try:
            district, index, embed_type, base_quality, builder_id, sort = _parse_base_list_state(ctx.message.components)
        except ValueError:
            await reply_privately(ctx, f"{ERROR_EMOJI} The paginated message is no longer available.")
            return
        if embed_type != "Defense Log":
            await reply_privately(ctx, f"{ERROR_EMOJI} Select **Defenses** to browse the log.")
            return

        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, index, sort, snapshot=snapshot)
        if base is None or str(base.id) != base_id:
            await reply_privately(ctx, f"{ERROR_EMOJI} This base is no longer on this page.")
            return

        state = BaseListState(district, index, embed_type, base_quality, builder_id, sort, total)
        if page_number is None:
            await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, defense_page=int(page)))
            return
        try:
            target = parse_page_number(page_number, defense_page_count(base)) - 1
        except InvalidPageError as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            return
        await ctx.edit("@original", **await self._base_list_payload(ctx, base, state, defense_page=target))

    @ipy.component_callback(re.compile(r"^base_page\|.*\|.*\|.*\|.*$"))
    async def base_page_button(self, ctx: ipy.ComponentContext):
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return

        modal_custom_id = ctx.custom_id.replace("base_page|", "base_page_modal|", 1)
        await ctx.send_modal(build_page_jump_modal(modal_custom_id))

    @ipy.modal_callback(re.compile(r"^base_page_modal\|.*\|.*\|.*\|.*$"))
    async def base_page_modal(self, ctx: ipy.ModalContext, **response):
        message = ctx.message
        if message is None:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return

        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        _, district, embed_type, base_quality, builder_id, *sort = ctx.custom_id.split("|")
        sort = sort[0] if sort else DEFAULT_BASE_LIST_SORT
        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)

        total = await query.count()
        if total == 0:
            await reply_privately(ctx, f"{ERROR_EMOJI} There are no matching bases anymore.")
            return

        try:
            page = parse_page_number(response["page"], total)
        except InvalidPageError as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            return

        index = page - 1
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, index, sort, total=total, snapshot=snapshot)
        if base is None:
            await reply_privately(ctx, f"{ERROR_EMOJI} This page no longer exists.")
            return

        state = BaseListState(district, index, embed_type, base_quality, builder_id, sort, total)
        await ctx.edit("@original", **await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    @ipy.component_callback("base_list_district_select")
    async def base_list_district_select(self, ctx: ipy.ComponentContext):
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        district = ctx.values[0]
        _, _, embed_type, base_quality, builder_id, sort = _parse_base_list_state(ctx.message.components)
        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, 0, sort, snapshot=snapshot)
        if base is None:
            msg = f"{ERROR_EMOJI} No bases found for `{district}`"
            if base_quality != "Any":
                msg += f" with **{base_quality}** quality"
            if builder_id != "Any":
                msg += f" built by <@{builder_id}>"
            msg += "."
            await reply_privately(ctx, msg)
            return

        state = BaseListState(district, 0, embed_type, base_quality, builder_id, sort, total)
        await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    @ipy.component_callback("base_list_embed_type_select")
    async def base_list_embed_type_select(self, ctx: ipy.ComponentContext):
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        embed_type = ctx.values[0]
        district, index, _, base_quality, builder_id, sort = _parse_base_list_state(ctx.message.components)
        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, index, sort, snapshot=snapshot)
        if base is None or base.link != displayed_base_link(ctx.message):
            await reply_privately(ctx, f"{ERROR_EMOJI} This base is no longer on this page.")
            return

        state = BaseListState(district, index, embed_type, base_quality, builder_id, sort, total)
        await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    @ipy.component_callback("base_list_sort_select")
    async def base_list_sort_select(self, ctx: ipy.ComponentContext):
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        sort = ctx.values[0]
        district, _, embed_type, base_quality, builder_id, _ = _parse_base_list_state(ctx.message.components)
        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, 0, sort, snapshot=snapshot)
        if base is None:
            await reply_privately(ctx, f"{ERROR_EMOJI} There are no matching bases anymore.")
            return

        state = BaseListState(district, 0, embed_type, base_quality, builder_id, sort, total)
        await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, snapshot=snapshot))
