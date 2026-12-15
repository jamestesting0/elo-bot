from dataclasses import dataclass
from typing import TypedDict

import interactions as ipy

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


def base_list_card(
        embed: ipy.Embed, base: BaseLayout, names: dict[str, str], records: list, page: int,
) -> ipy.ContainerComponent:
    title = embed.title.removeprefix("**").removesuffix("**")
    header = ipy.TextDisplayComponent(f"## {title}\n{embed.description}")
    details: list[ipy.BaseComponent] = [ipy.TextDisplayComponent(f"{field.name}\n{field.value}") for field in embed.fields]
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
