import re
from urllib.parse import quote

import interactions as ipy
from interactions.client.const import EMBED_FIELD_VALUE_LENGTH, EMBED_MAX_DESC_LENGTH

from elo_bot.config.game import HOST_CLAN_OPTIONS
from elo_bot.config.presentation import CLAN_LINK_PREFIX
from elo_bot.db import Clan

# Selecting an available clan locks it; selecting a locked or occupied clan frees it.
CLAN_SELECT_PLACEHOLDER = "🛡️ Select a clan to lock or free"


def clan_availability_entry(clan: Clan, status: str) -> str:
    name = re.sub(r"([\\\[\]*_~`|])", r"\\\1", clan.name)
    url = CLAN_LINK_PREFIX + quote(clan.tag.removeprefix("#"), safe="")
    return f"**[{name}]({url})**\n{status}"


def set_clan_availability_entries(embed: ipy.Embed, entries: list[str]) -> None:
    blocks = [""]
    for entry in entries:
        combined = "\n\n".join(filter(None, (blocks[-1], entry)))
        limit = EMBED_MAX_DESC_LENGTH if len(blocks) == 1 else EMBED_FIELD_VALUE_LENGTH
        if len(combined) > limit:
            blocks.append(entry)
        else:
            blocks[-1] = combined

    embed.description = blocks[0]
    embed.fields = [ipy.EmbedField(name="\u200b", value=block) for block in blocks[1:]]


def clan_availability_controls() -> list[ipy.ActionRow]:
    return [
        ipy.ActionRow(ipy.StringSelectMenu(*HOST_CLAN_OPTIONS, placeholder=CLAN_SELECT_PLACEHOLDER,
                                           custom_id="free_clan_select")),
        ipy.ActionRow(ipy.Button(style=ipy.ButtonStyle.GRAY, label="View Accounts", custom_id="view_accounts",
                                 emoji="🔎")),
    ]
