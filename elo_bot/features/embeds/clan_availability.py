import asyncio
import re
from urllib.parse import quote

import interactions as ipy
from interactions.client.const import EMBED_FIELD_VALUE_LENGTH, EMBED_MAX_DESC_LENGTH

from elo_bot.config.game import HOST_CLAN_OPTIONS
from elo_bot.config.presentation import CLAN_LINK_PREFIX
from elo_bot.db import Clan, Match
from elo_bot.discord.mentions import mention_user
from elo_bot.features.base_store.slots import collect_base_store_slot_owners, format_clan_availability_status

# Selecting an available clan locks it; selecting a locked or occupied clan frees it.
CLAN_SELECT_PLACEHOLDER = "🛡️ Select a clan to lock or free"


def clan_availability_entry(clan: Clan, status: str) -> str:
    name = re.sub(r"([\\\[\]*_~`|])", r"\\\1", clan.name)
    url = CLAN_LINK_PREFIX + quote(clan.tag.removeprefix("#"), safe="")
    return f"**[{name}]({url})**\n{status}"


async def clan_availability_entries(guild: ipy.Guild, clans: list[Clan], matches: list[Match]) -> list[str]:
    """One entry per clan: its availability and stored-base slots, with players shown by name."""
    slot_owners = collect_base_store_slot_owners(matches)
    statuses = {clan.tag: format_clan_availability_status(clan, slot_owners) for clan in clans}
    user_ids = list(dict.fromkeys(re.findall(r"<@!?(\d+)>", "\n".join(statuses.values()))))
    members = await asyncio.gather(*(guild.fetch_member(user_id) for user_id in user_ids))
    names = {
        user_id: mention_user(member, user_id, include_wishlist_tab=False)
        for user_id, member in zip(user_ids, members)
    }
    return [
        clan_availability_entry(clan, re.sub(
            r"<@!?(\d+)>", lambda mention: names.get(mention.group(1), mention.group(0)), statuses[clan.tag],
        ))
        for clan in clans
    ]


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
