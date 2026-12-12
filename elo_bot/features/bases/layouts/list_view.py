from dataclasses import dataclass
from typing import TypedDict

import interactions as ipy

from elo_bot.core.links import extract_base_link
from elo_bot.db import BaseLayout
from elo_bot.discord.embeds import embed_color, v2_footer_text
from elo_bot.discord.pagination import build_page_button
from elo_bot.features.bases.layouts.ui import _base_details_embed, _base_names, _defense_log_line


_DEFENSES_PER_PAGE = 7


@dataclass(frozen=True, slots=True)
class BaseListState:
    district: str
    index: int
    embed_type: str
    quality: str
    builder_id: str
    sort: str
    total: int


class BaseListPayload(TypedDict, total=False):
    embed: ipy.Embed
    embeds: list[ipy.Embed]
    components: list[ipy.BaseComponent]
    allowed_mentions: ipy.AllowedMentions


def displayed_base_link(message: ipy.Message) -> str:
    if message.embeds:
        return extract_base_link(message.embeds[0].description or "")
    for component in message.components or []:
        if isinstance(component, ipy.ContainerComponent) and component.components:
            header = component.components[0]
            if isinstance(header, ipy.TextDisplayComponent):
                return extract_base_link(header.content.partition("\n")[2])
    return ""


def base_list_card(
        embed: ipy.Embed, image_url: str, *log_components: ipy.TextDisplayComponent,
) -> ipy.ContainerComponent:
    title = embed.title.removeprefix("**").removesuffix("**")
    header = ipy.TextDisplayComponent(f"## {title}\n{embed.description}")
    details = [ipy.TextDisplayComponent(f"{field.name}\n{field.value}") for field in embed.fields]
    image = ipy.MediaGalleryComponent([ipy.MediaGalleryItem(ipy.UnfurledMediaItem(url=image_url))])
    footer = ipy.TextDisplayComponent(v2_footer_text())
    return ipy.ContainerComponent(header, *details, *log_components, image, footer, accent_color=embed_color())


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


async def base_defense_components(guild: ipy.Guild, base: BaseLayout, page: int) -> list[ipy.BaseComponent]:
    pages = max(1, defense_page_count(base))
    page = min(page, pages - 1)
    end = len(base.records) - page * _DEFENSES_PER_PAGE
    records = base.records[max(0, end - _DEFENSES_PER_PAGE):end]
    names = await _base_names(guild, base.builder_id, {record[0] for record in records})
    embed = _base_details_embed(base, names)
    log = "\n".join(_defense_log_line(record, names) for record in reversed(records))
    defenses = ipy.TextDisplayComponent(f"**Defenses**\n{log or 'No defenses so far'}")
    components: list[ipy.BaseComponent] = [base_list_card(embed, base.image_url, defenses)]
    if pages > 1:
        components.append(_defense_page_controls(str(base.id), page, pages))
    return components
