import logging

import aiohttp
import coc
from coc.abc import BaseClan

from elo_bot.db import Clan


async def get_publication_clan(client: coc.Client, clan_tag: str) -> BaseClan:
    """Keep the persisted reservation usable when CoC cannot supply display metadata."""
    try:
        return await client.get_clan(clan_tag)
    except (coc.HTTPException, aiohttp.ClientError, TimeoutError):
        logging.exception("Could not look up clan %s for stored-base publication", clan_tag)
        stored = await Clan.find_one({"tag": clan_tag})
        if stored is None:
            raise
        return BaseClan(data={"name": stored.name, "tag": coc.utils.correct_tag(stored.tag)}, client=None)
