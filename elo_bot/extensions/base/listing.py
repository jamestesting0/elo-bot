import re

import interactions as ipy
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

import elo_bot.extensions.base.groups as groups
from elo_bot.config.emojis import BASE_QUALITY_EMOJIS, ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.game import BASE_TIERS, DISTRICT_CHOICES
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
    BaseListPayload, BaseListState, base_list_card, defense_page_count, defense_records,
)
from elo_bot.features.bases.layouts.placement import placement_update
from elo_bot.features.bases.layouts.queries import (
    DEFAULT_BASE_LIST_SORT, ELO_SORTS, BaseExtractionAutocompleteRow, _one_listed_base, find_visible_base,
    locate_base, visible_bases,
)
from elo_bot.features.bases.layouts.ratings import RatingSnapshot
from elo_bot.features.bases.layouts.ui import (
    BASE_LIST_SORTS,
    _build_base_list_components,
    _parse_base_list_id,
    _parse_base_list_state,
    _base_names,
    construct_base_embed,
    send_base_choices,
)


def _owns_base_list(ctx: ipy.ComponentContext | ipy.ModalContext) -> bool:
    interaction = ctx.message.interaction or getattr(ctx.message, "interaction_metadata", None)
    return bool(ctx.author and interaction and int(ctx.author.id) == int(interaction.user))


def _can_edit_base_quality(bot: ipy.Client, author: ipy.Member | ipy.User | None) -> bool:
    if author is None:
        return False
    has_role = getattr(author, "has_any_role", None)
    if callable(has_role) and has_role(LVL1_ROLES):
        return True
    try:
        author_id = int(author.id)
    except (TypeError, ValueError):
        return False
    if author_id in WHITELISTED_STAFFS:
        return True
    owner = getattr(bot, "owner", None)
    owner_id = getattr(owner, "id", None)
    return owner_id is not None and str(author.id) == str(owner_id)


def _base_lookup_key(base: BaseLayout) -> str:
    raw = str(base.id)
    return raw if PydanticObjectId.is_valid(raw) else base.link


def _current_defense_page(components, base_id: str) -> int:
    prefix = f"base_defense|{base_id}|"
    for item in components or []:
        if isinstance(item, ipy.ContainerComponent):
            for child in item.components:
                for control in getattr(child, "components", ()):
                    custom_id = getattr(control, "custom_id", None) or ""
                    if custom_id.startswith(prefix) and custom_id.endswith("|jump"):
                        return int(custom_id.split("|")[2])
    return 0


def _no_matching_bases_message(district: str, quality: str, builder_id: str) -> str:
    parts = [f"{ERROR_EMOJI} No bases found"]
    if district != "Any":
        parts.append(f"for `{district}`")
    if quality != "Any":
        parts.append(f"with **{quality}** quality")
    if builder_id != "Any":
        parts.append(f"built by <@{builder_id}>")
    return " ".join(parts) + "."


class BaseListCommands:
    base = groups.base

    async def _list_ratings(self) -> RatingSnapshot | None:
        try:
            return await self._base_ratings.load(for_view=True)
        except PyMongoError:
            return None

    async def _base_list_payload(
            self, ctx: ipy.SlashContext | ipy.ComponentContext | ipy.ModalContext,
            base: BaseLayout, state: BaseListState, *, defense_page: int = 0,
            snapshot: RatingSnapshot | None = None,
    ) -> BaseListPayload:
        rows = _build_base_list_components(
            state.district, state.index, state.quality, state.builder_id, state.total, state.sort,
        )
        message = ctx.message if isinstance(ctx, (ipy.ComponentContext, ipy.ModalContext)) else None
        guild = await member_guild(ctx)
        page, records = defense_records(base, defense_page)
        names = await _base_names(guild, base.builder_id, {record[0] for record in records})
        if base.records and state.sort not in ELO_SORTS:
            snapshot = await self._list_ratings()
        rating = snapshot.ratings.get(base.id) if snapshot else None
        editable = _can_edit_base_quality(self.bot, getattr(ctx, "author", None)) and base.quality in BASE_TIERS
        embed = construct_base_embed(
            base, "View", names=names, rating=rating, **({"include_quality": False} if editable else {}),
        )
        if base.records and snapshot is None:
            embed.fields[-1].value += "\nElo is temporarily unavailable."
        elif rating and snapshot.stale:
            embed.fields[-1].value += f"\nCached rating from <t:{snapshot.built_at}:R>."
        card = base_list_card(embed, base, names, records, page, editable_quality=editable)

        payload: BaseListPayload = {"components": [card, *rows], "allowed_mentions": ipy.AllowedMentions.none()}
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
        state = BaseListState(district, index, quality, builder_id, sort, total)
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

        district, index, base_quality, builder_id, sort = _parse_base_list_id(ctx.custom_id)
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

        state = BaseListState(district, index, base_quality, builder_id, sort, total)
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
            district, index, base_quality, builder_id, sort = _parse_base_list_state(ctx.message.components)
        except ValueError:
            await reply_privately(ctx, f"{ERROR_EMOJI} The paginated message is no longer available.")
            return

        query = await visible_bases(self.bot, ctx.author, district, base_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, index, sort, snapshot=snapshot)
        if base is None or str(base.id) != base_id:
            await reply_privately(ctx, f"{ERROR_EMOJI} This base is no longer on this page.")
            return

        state = BaseListState(district, index, base_quality, builder_id, sort, total)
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

        _, district, _, base_quality, builder_id, *sort = ctx.custom_id.split("|")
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

        state = BaseListState(district, index, base_quality, builder_id, sort, total)
        await ctx.edit("@original", **await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    async def _update_base_list_filter(
            self, ctx: ipy.ComponentContext, *, district: str | None = None,
            quality: str | None = None, sort: str | None = None,
    ) -> None:
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)

        try:
            cur_district, _, cur_quality, builder_id, cur_sort = _parse_base_list_state(ctx.message.components)
        except ValueError:
            await reply_privately(ctx, f"{ERROR_EMOJI} The paginated message is no longer available.")
            return

        new_district = cur_district if district is None else district
        new_quality = cur_quality if quality is None else quality
        new_sort = cur_sort if sort is None else sort
        query = await visible_bases(self.bot, ctx.author, new_district, new_quality, builder_id)
        snapshot = await self._list_ratings() if new_sort in ELO_SORTS else None
        base, total = await _one_listed_base(query, 0, new_sort, snapshot=snapshot)
        if base is None:
            msg = (
                f"{ERROR_EMOJI} There are no matching bases anymore."
                if sort is not None
                else _no_matching_bases_message(new_district, new_quality, builder_id)
            )
            await reply_privately(ctx, msg)
            return

        state = BaseListState(new_district, 0, new_quality, builder_id, new_sort, total)
        await ctx.edit_origin(**await self._base_list_payload(ctx, base, state, snapshot=snapshot))

    @ipy.component_callback("base_list_district_select")
    async def base_list_district_select(self, ctx: ipy.ComponentContext):
        await self._update_base_list_filter(ctx, district=ctx.values[0])

    @ipy.component_callback("base_list_quality_select")
    async def base_list_quality_select(self, ctx: ipy.ComponentContext):
        await self._update_base_list_filter(ctx, quality=ctx.values[0])

    @ipy.component_callback("base_list_sort_select")
    async def base_list_sort_select(self, ctx: ipy.ComponentContext):
        await self._update_base_list_filter(ctx, sort=ctx.values[0])

    @ipy.component_callback(re.compile(r"^base_quality_edit\|[^|]+\|[^|]+\|\d+$"))
    async def base_quality_edit(self, ctx: ipy.ComponentContext):
        if ctx.message is None:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return
        if not _owns_base_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return
        if not _can_edit_base_quality(self.bot, ctx.author):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!", ephemeral=True)
            return

        new_quality = ctx.values[0] if ctx.values else ""
        _, base_id, expected_quality, expected_revision_str = ctx.custom_id.split("|")
        expected_revision = int(expected_revision_str)
        if new_quality not in BASE_TIERS or expected_quality not in BASE_TIERS:
            await ctx.send(f"{ERROR_EMOJI} Invalid base quality.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        try:
            district, index, filter_quality, builder_id, sort = _parse_base_list_state(ctx.message.components)
        except ValueError:
            await reply_privately(ctx, f"{ERROR_EMOJI} The paginated message is no longer available.")
            return

        visible_all = await visible_bases(self.bot, ctx.author, "Any", "Any", "Any")
        base = await find_visible_base(visible_all, base_id)
        if (base is None or base.quality != expected_quality
                or len(getattr(base, "tier_history", ()) or ()) != expected_revision):
            await reply_privately(ctx, f"{ERROR_EMOJI} This base changed or was removed. Nothing was changed.")
            return

        changed = new_quality != expected_quality
        if changed:
            query_filter, update = placement_update(
                {"_id": base.id, "link": base.link},
                {"quality": new_quality},
                expected_quality,
                expected_revision,
            )
            updated = await base.get_pymongo_collection().update_one(query_filter, update)
            if updated.matched_count == 0:
                await reply_privately(ctx, f"{ERROR_EMOJI} This base changed or was removed. Nothing was changed.")
                return

        receipt = (
            f"{SUCCESS_EMOJI} Quality updated: "
            f"{BASE_QUALITY_EMOJIS[expected_quality]} {expected_quality} → "
            f"{BASE_QUALITY_EMOJIS[new_quality]} {new_quality}."
        )
        list_query = await visible_bases(self.bot, ctx.author, district, filter_quality, builder_id)
        snapshot = await self._list_ratings() if sort in ELO_SORTS else None
        left_filter = changed and filter_quality not in ("Any", new_quality)
        if not left_filter:
            refreshed, located_index, total = await locate_base(
                list_query, _base_lookup_key(base), sort, snapshot=snapshot,
            )
            if refreshed is not None:
                defense_page = _current_defense_page(ctx.message.components, str(refreshed.id))
                state = BaseListState(district, located_index, filter_quality, builder_id, sort, total)
                payload = await self._base_list_payload(
                    ctx, refreshed, state, defense_page=defense_page, snapshot=snapshot,
                )
                try:
                    await ctx.edit_origin(**payload)
                except ipy.errors.HTTPException:
                    if changed:
                        await reply_privately(ctx, f"{receipt} Could not refresh this view.")
                    else:
                        raise
                return

        next_base, total = await _one_listed_base(list_query, index, sort, snapshot=snapshot)
        if total > 0 and next_base is None:
            index = clamp_page(index + 1, total) - 1
            next_base, total = await _one_listed_base(list_query, index, sort, total=total, snapshot=snapshot)

        if next_base is None or total == 0:
            card = ipy.ContainerComponent(
                ipy.TextDisplayComponent("No matching bases remain."), accent_color=embed_color(),
            )
            rows = _build_base_list_components(district, 0, filter_quality, builder_id, 0, sort)
            payload: BaseListPayload = {
                "components": [card, *rows], "allowed_mentions": ipy.AllowedMentions.none(),
            }
            if ctx.message.embeds:
                payload["embeds"] = []
        else:
            state = BaseListState(district, index, filter_quality, builder_id, sort, total)
            payload = await self._base_list_payload(ctx, next_base, state, snapshot=snapshot)

        try:
            await ctx.edit_origin(**payload)
        except ipy.errors.HTTPException:
            if changed:
                await reply_privately(ctx, f"{receipt} Could not refresh this view.")
                return
            raise
        if left_filter:
            await reply_privately(ctx, receipt)
