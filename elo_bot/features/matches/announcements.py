"""Match embed fields: the public announcement and the thread message show Host and Host Clan only once set."""
from collections.abc import Mapping, Sequence
from typing import Final, Protocol

import interactions as ipy

from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import footer_image
from elo_bot.discord.mentions import mention_user

ANNOUNCEMENT_FIELDS: Final = ("**Players**", "**Host**", "**Time**", "**Host Clan**")
THREAD_FIELDS: Final = ("**Time**", "**Host**", "**Host Clan**")
# Older match embeds showed unset hosts and clans with this placeholder instead of leaving the field out.
LEGACY_UNSET: Final = "Not assigned"


class LinkedClan(Protocol):
    name: str
    share_link: str


def host_value(member: ipy.User | ipy.Member | None, host_id: str | int | None) -> str | None:
    return mention_user(member, host_id, mention_type="Helper") if host_id else None


def clan_value(clan: LinkedClan | None) -> str | None:
    return f"[{clan.name}]({clan.share_link})" if clan else None


def match_embed(title: str, order: Sequence[str], values: Mapping[str, str | None], *,
                color: ipy.Color | int) -> ipy.Embed:
    embed = ipy.Embed(title=title, footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()), color=color)
    set_fields(embed, order, values)
    return embed


def announcement_embed(title: str, *, players: str, host: str | None, time: str, host_clan: str | None,
                       color: ipy.Color | int) -> ipy.Embed:
    return match_embed(title, ANNOUNCEMENT_FIELDS, {"**Players**": players, "**Host**": host, "**Time**": time,
                                                    "**Host Clan**": host_clan}, color=color)


def field_value(embed: ipy.Embed, name: str) -> str | None:
    return next((field.value for field in embed.fields if field.name == name), None)


def set_fields(embed: ipy.Embed, order: Sequence[str], values: Mapping[str, str | None]) -> None:
    """Set the named fields in `order`; a None value removes its field. Other fields stay where they are.

    Placeholder fields left by older posts are removed, so an edited post only shows what is set.
    """
    embed.fields = [field for field in embed.fields if not (field.name in order and field.value == LEGACY_UNSET)]
    for name, value in values.items():
        index = next((index for index, field in enumerate(embed.fields) if field.name == name), None)
        if value is None:
            if index is not None:
                del embed.fields[index]
        elif index is not None:
            embed.fields[index].value = value
        else:
            rank = order.index(name)
            position = next((index for index, field in enumerate(embed.fields)
                             if field.name in order and order.index(field.name) > rank), len(embed.fields))
            embed.fields.insert(position, ipy.EmbedField(name=name, value=value))


def update_announcement(embed: ipy.Embed, *, host: str | None, host_clan: str | None) -> None:
    """Rewrite a posted announcement's Host and Host Clan by name.

    Older posts carry the host in a description sentence and have no Host field; this gives them the current layout.
    """
    embed.description = None
    set_fields(embed, ANNOUNCEMENT_FIELDS, {"**Host**": host, "**Host Clan**": host_clan})
