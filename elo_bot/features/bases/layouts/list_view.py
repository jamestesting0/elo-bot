from dataclasses import dataclass
from typing import TypedDict

import interactions as ipy

from elo_bot.config.emojis import BASE_QUALITY_EMOJIS
from elo_bot.config.game import BASE_TIERS
from elo_bot.db import BaseLayout
from elo_bot.discord.embeds import embed_color, v2_footer_text
from elo_bot.discord.pagination import build_page_button
from elo_bot.features.bases.layouts.ui import _defense_log_line


_DEFENSES_PER_PAGE = 5


@dataclass(frozen=True, slots=True)
class BaseListState:
    district: str
    index: int
    quality: str
    builder_id: str
    sort: str
    total: int


class BaseListPayload(TypedDict, total=False):
    embeds: list[ipy.Embed]
    components: list[ipy.BaseComponent]
    allowed_mentions: ipy.AllowedMentions


def _quality_edit_row(base: BaseLayout) -> ipy.ActionRow:
    revision = len(getattr(base, "tier_history", ()) or ())
    menu = ipy.StringSelectMenu(
        *(ipy.StringSelectOption(
            label=tier, value=tier, emoji=BASE_QUALITY_EMOJIS[tier], default=base.quality == tier,
        ) for tier in BASE_TIERS),
        placeholder="🏷️ Change base quality",
        custom_id=f"base_quality_edit|{base.id}|{base.quality}|{revision}",
    )
    return ipy.ActionRow(menu)


def base_list_card(
        embed: ipy.Embed, base: BaseLayout, names: dict[str, str], records: list, page: int,
        *, editable_quality: bool = False,
) -> ipy.ContainerComponent:
    title = embed.title.removeprefix("**").removesuffix("**")
    header = ipy.TextDisplayComponent(f"## {title}\n{embed.description}")
    details: list[ipy.BaseComponent] = []
    if editable_quality and base.quality in BASE_TIERS:
        details.append(_quality_edit_row(base))
    details.extend(ipy.TextDisplayComponent(f"{field.name}\n{field.value}") for field in embed.fields)
    if records:
        log = "\n".join(_defense_log_line(record, names) for record in reversed(records))
        details.append(ipy.TextDisplayComponent(f"**Defenses**\n{log}"))
        pages = defense_page_count(base)
        if pages > 1:
            details.append(_defense_page_controls(str(base.id), page, pages))
    image = ipy.MediaGalleryComponent([ipy.MediaGalleryItem(ipy.UnfurledMediaItem(url=base.image_url))])
    footer = ipy.TextDisplayComponent(v2_footer_text())
    return ipy.ContainerComponent(header, *details, image, footer, accent_color=embed_color())


def _defense_page_controls(base_id: str, page: int, pages: int) -> ipy.ActionRow:
    return ipy.ActionRow(
        ipy.Button(
            style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 0,
            custom_id=f"base_defense|{base_id}|{max(0, page - 1)}|newer",
        ),
        build_page_button(page + 1, pages, f"base_defense|{base_id}|{page}|jump"),
        ipy.Button(
            style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page == pages - 1,
            custom_id=f"base_defense|{base_id}|{min(pages - 1, page + 1)}|older",
        ),
    )


def defense_page_count(base: BaseLayout) -> int:
    return (len(base.records) + _DEFENSES_PER_PAGE - 1) // _DEFENSES_PER_PAGE


def defense_records(base: BaseLayout, page: int) -> tuple[int, list]:
    pages = max(1, defense_page_count(base))
    page = min(page, pages - 1)
    end = len(base.records) - page * _DEFENSES_PER_PAGE
    return page, base.records[max(0, end - _DEFENSES_PER_PAGE):end]
