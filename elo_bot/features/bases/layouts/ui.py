import difflib
import asyncio
from collections import Counter

import interactions as ipy
from interactions.client.const import EMBED_FIELD_VALUE_LENGTH

from elo_bot.config.emojis import BASE_QUALITY_EMOJIS, ERROR_EMOJI, LOADING_EMOJI, RANK_EMOJIS, STAR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.game import BASE_TIERS, DISTRICT_CHOICES
from elo_bot.config.presentation import FOOTER_TEXT, LB_ENTRIES_PER_PAGE
from elo_bot.core.base_elo import display_base_elo
from elo_bot.core.links import format_base_link
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.pagination import build_page_button
from elo_bot.features.bases.layouts.queries import (
    DEFAULT_BASE_LIST_SORT, BaseExtractionAutocompleteRow, BaseLeaderboardRow, base_performance,
)
from elo_bot.features.bases.layouts.ratings import BaseRating


_DEFENSE_LOG_MAX_ENTRIES = 10
BASE_LIST_SORTS = {
    "best": "Best Performance First",
    "worst": "Worst Performance First",
    "most": "Most Entries First",
    "fewest": "Fewest Entries First",
    "recent": "Recently Attacked First",
    "newest": "Newest First",
    DEFAULT_BASE_LIST_SORT: "Oldest First",
    "elo_hi": "Highest Elo First",
    "elo_lo": "Lowest Elo First",
}


def _fingerprint_status_emoji(status: str) -> ipy.PartialEmoji:
    if status in {"pending", "running"}:
        return LOADING_EMOJI
    if status in {"ready", "succeeded", "completed"}:
        return SUCCESS_EMOJI
    return ERROR_EMOJI


def _builder_names(bot: ipy.Client) -> dict[str, str]:
    names = getattr(bot, "builder_names", None)
    if names is None:
        names = {}
        bot.builder_names = names
    return names


def _cached_user_name(user) -> str | None:
    if user is None:
        return None
    tag = getattr(user, "tag", None)
    if isinstance(tag, str) and tag:
        return tag
    username = getattr(user, "username", None)
    if isinstance(username, str) and username:
        return username if username.startswith("@") else f"@{username}"
    name = str(user)
    return name if name else None


def _builder_choice_label(bot: ipy.Client, guild: ipy.Guild | None, builder_id: str | None) -> str:
    if not builder_id:
        return "@anonymous"
    builder_id = str(builder_id)
    names = _builder_names(bot)
    cached_name = names.get(builder_id)
    if cached_name:
        return cached_name
    cached = guild.get_member(builder_id) if guild is not None else None
    if cached is None:
        cached = bot.get_user(builder_id)
    name = _cached_user_name(cached)
    if name:
        names[builder_id] = name
        return name
    return f"<@{builder_id}>"


async def send_base_choices(
        bot: ipy.Client, ctx: ipy.AutocompleteContext, bases: list[BaseExtractionAutocompleteRow],
) -> None:
    choices = {}
    for base in bases:
        builder = _builder_choice_label(bot, ctx.guild, base.builder_id)
        short_id = str(base.id)[-6:]
        choices[f"{base.district} {builder} {short_id}".lower()] = {
            "name": f"{base.district} by {builder} ({short_id})"[:100],
            "value": str(base.id),
        }

    if not choices:
        return await ctx.send([])

    user_input = ctx.input_text or ""
    if not user_input:
        return await ctx.send(list(choices.values())[:25])

    returns = difflib.get_close_matches(
        user_input.lower(),
        choices.keys(),
        n=25,
        cutoff=0.15,
    )
    await ctx.send([choices[item] for item in returns])


def _parse_base_lb_title(title: str):
    """extract district and optional quality from embed title."""
    # "Best X Bases (Quality)"; messages posted before the title was shortened say "Best Performing".
    cleaned = title.replace("**", "").removeprefix("Best ").removeprefix("Performing ")

    quality = None
    if cleaned.endswith(")"):
        # extract quality from parentheses
        base_part, quality = cleaned.rsplit("(", 1)
        quality = quality.rstrip(")")
        cleaned = base_part.strip()

    district = cleaned.replace(" Bases", "")
    return district, quality


async def construct_base_leaderboard_string(
    bot: ipy.Client, bases_sorted: list[BaseLeaderboardRow] | list[BaseRating], starting_index: int = 0,
) -> str:
    leaderboard = ""
    page = bases_sorted[starting_index:starting_index + LB_ENTRIES_PER_PAGE]
    builders = iter(await asyncio.gather(
        *(bot.fetch_user(base.builder_id) for base in page if base.builder_id),
        return_exceptions=True,
    ))
    for index, base in enumerate(page):
        builder = next(builders) if base.builder_id else None
        if isinstance(builder, BaseException):
            raise builder
        builder_mention = mention_user(builder, base.builder_id, mention_type="Builder")

        rank_index = starting_index + index
        if rank_index > 2:
            emoji = f"**#{rank_index + 1}**"
        else:
            emoji = RANK_EMOJIS[rank_index]

        if isinstance(base, BaseRating):
            count = base.attackers
            value = str(base.elo)
        else:
            count = len(base.records)
            stars, destruction = base_performance(base.records) if count else (0, 0)
            value = f"{stars:.2f}⭐ {destruction:.2f}%"

        leaderboard += f"{emoji} {builder_mention} `{count:,}` → `{value}`\n"

    return leaderboard


async def _base_names(guild: ipy.Guild, builder_id: str | None, user_ids: set[str]) -> dict[str, str]:
    if builder_id:
        user_ids = user_ids | {builder_id}
    members = await asyncio.gather(*(guild.fetch_member(user_id) for user_id in user_ids))
    return {user_id: mention_user(member, user_id, mention_type="Builder" if user_id == builder_id else "Player")
            for user_id, member in zip(user_ids, members)}


async def base_embed_names(guild: ipy.Guild, base: BaseLayout, embed_type: str) -> dict[str, str]:
    user_ids = {record[0] for record in base.records[-_DEFENSE_LOG_MAX_ENTRIES:]} if embed_type == "Defense Log" else set()
    return await _base_names(guild, base.builder_id, user_ids)


def _defense_log_line(record: list | tuple, names: dict[str, str]) -> str:
    line = f"{names[record[0]]} → {record[1]}{STAR_EMOJI} {record[2]}%"
    if len(record) >= 4 and record[3] is not None:
        ts = ipy.Timestamp.fromtimestamp(record[3]).format(ipy.TimestampStyles.RelativeTime)
        line += f" {ts}"
    return line


def _base_details_embed(
        base: BaseLayout, names: dict[str, str], *, inline_details: bool, include_quality: bool = True,
) -> ipy.Embed:
    builder = names[base.builder_id] if base.builder_id else mention_user(None, mention_type="Builder")
    quality = f"{BASE_QUALITY_EMOJIS[base.quality]} {base.quality}"

    expiration_ts = ipy.Timestamp.fromtimestamp(base.expiration_date)
    expiration_ts = expiration_ts.format(style=ipy.TimestampStyles.RelativeTime)
    separator = " · " if inline_details else "\n"

    embed = ipy.Embed(
        title=f"**{base.district} Base**",
        description=f"{format_base_link(base.link)}{separator}*Expires {expiration_ts}*",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color()
    )

    if inline_details:
        embed.description += f"\nBy: {builder} · {quality}" if include_quality else f"\nBy: {builder}"
    else:
        embed.add_field(name="**Base Builder**", value=builder)
        embed.add_field(name="**Base Quality**", value=quality)
    embed.set_image(base.image_url)
    return embed


def construct_base_embed(
        base: BaseLayout, embed_type: str = "Performance", *, names: dict[str, str], rating: BaseRating | None = None,
        include_quality: bool = True,
) -> ipy.Embed:
    embed = _base_details_embed(base, names, inline_details=embed_type == "View", include_quality=include_quality)

    if embed_type in ("Performance", "View"):
        entries = len(base.records)
        if not entries:
            value = "No defenses so far"
            if base.elo_seed:
                seed = display_base_elo(base.elo_seed.rating)
                label = f"Elo: `{seed}`" if embed_type == "View" else f"Base Elo: `{seed}`"
                value = f"{label} (provisional)\n{value}"
            embed.add_field(name="**Performance**", value=value)
            return embed
        counts = Counter(record[1] for record in base.records)
        stars, destruction = base_performance(base.records)
        rates = [f"`{counts[n] * 100 / entries:.2f}%`" for n in (1, 2, 3)]
        if embed_type == "View":
            summary = "1 entry" if entries == 1 else f"{entries:,} entries"
            if rating:
                suffix = " (provisional)" if rating.provisional else ""
                summary = f"Elo: `{rating.elo}`{suffix} · {summary}"
            rows = [
                summary,
                f"Hitrate: `{stars:.2f}⭐ {destruction:.2f}%`",
                " · ".join(f"{n}{STAR_EMOJI} {rate}" for n, rate in enumerate(rates, 1)),
            ]
        else:
            rows = [f"{str(STAR_EMOJI) * n} Rate: {rate}" for n, rate in enumerate(rates, 1)]
            rows.extend([f"Hitrate: `{stars:.2f}⭐ {destruction:.2f}%`", f"Total Entries: `{entries}`"])
        embed.add_field(name="**Performance**", value="\n".join(rows))

    if embed_type == "Defense Log":
        log = ""
        for record in reversed(base.records[-_DEFENSE_LOG_MAX_ENTRIES:]):
            line = _defense_log_line(record, names)
            updated_log = f"{log}\n{line}" if log else line
            if len(updated_log) > EMBED_FIELD_VALUE_LENGTH:
                break
            log = updated_log

        embed.add_field(
            name="**Defense Log**",
            value=log or "No defenses so far"
        )

    return embed


def _iter_message_components(components):
    rows = [components] if isinstance(components, ipy.ActionRow) else components or []
    for row in rows:
        yield from getattr(row, "components", [])


def _parse_base_list_id(custom_id: str) -> tuple[str, int, str, str, str]:
    """Read a pager button's state; buttons sent before sorting existed keep the original order."""
    _, district, index, _, base_quality, builder_id, *sort = custom_id.split("|")
    return district, int(index), base_quality, builder_id, sort[0] if sort else DEFAULT_BASE_LIST_SORT


def _parse_base_list_state(components):
    for component in _iter_message_components(components):
        custom_id = getattr(component, "custom_id", None) or ""
        if custom_id.startswith("base_left|") or custom_id.startswith("base_right|"):
            return _parse_base_list_id(custom_id)
    raise ValueError("missing base list pagination state")


def _build_base_list_components(
        district: str, index: int, base_quality: str, builder_id: str, total: int, sort: str,
):
    district_select = ipy.StringSelectMenu(
        ipy.StringSelectOption(label="All Districts", value="Any", default=district == "Any"),
        *(ipy.StringSelectOption(label=str(choice.name), value=str(choice.value), default=district == str(choice.value))
          for choice in DISTRICT_CHOICES),
        placeholder="📊 Select the district type",
        custom_id="base_list_district_select",
    )
    quality_select = ipy.StringSelectMenu(
        ipy.StringSelectOption(label="All Qualities", value="Any", default=base_quality == "Any"),
        *(ipy.StringSelectOption(label=quality, value=quality, default=base_quality == quality)
          for quality in BASE_TIERS),
        placeholder="🏷️ Select the base quality",
        custom_id="base_list_quality_select",
    )
    sort_select = ipy.StringSelectMenu(
        *(ipy.StringSelectOption(label=label, value=value, default=sort == value,
                                 description="Default" if value == DEFAULT_BASE_LIST_SORT else None)
          for value, label in BASE_LIST_SORTS.items()),
        placeholder="↕️ Sort the bases",
        custom_id="base_list_sort_select",
    )
    # Keep the view slot so existing buttons and jump modals use the same format.
    filters = f"Performance|{base_quality}|{builder_id}|{sort}"
    state = f"{district}|{index}|{filters}"
    left_button = ipy.Button(
        style=ipy.ButtonStyle.PRIMARY,
        label="◀️️",
        custom_id=f"base_left|{state}",
        disabled=total == 0 or index == 0,
    )
    page_number_button = build_page_button(
        0 if total == 0 else index + 1,
        total,
        f"base_page|{district}|{filters}",
        disabled=total == 0,
    )
    right_button = ipy.Button(
        style=ipy.ButtonStyle.PRIMARY,
        label="▶️",
        custom_id=f"base_right|{state}",
        disabled=(total == 0 or total - 1 <= index),
    )
    return [
        ipy.ActionRow(district_select),
        ipy.ActionRow(quality_select),
        ipy.ActionRow(sort_select),
        ipy.ActionRow(left_button, page_number_button, right_button),
    ]
