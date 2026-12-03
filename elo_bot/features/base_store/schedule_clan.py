import logging
from collections.abc import Iterable

import coc
import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.db import Match
from elo_bot.features.base_store.channel_context import ScheduledBaseStoreContext
from elo_bot.features.base_store.clan_lookup import get_publication_clan
from elo_bot.features.hosting.start_ui import scheduled_thread_embed, start_components
from elo_bot.features.matches.announcements import THREAD_FIELDS, clan_value, set_fields
from elo_bot.features.matches.messages import MatchMessagePublicationError, MatchMessageState, publish_match_message
from elo_bot.features.matches.timing import awaiting_scheduled_start


async def show_stored_host_clan(
        ctx: ipy.SlashContext | ScheduledBaseStoreContext,
        coc_client: coc.Client,
        match: Match,
        sides: Iterable[int],
        clan_tag: str,
) -> None:
    """Show the clan holding the stored bases on each scheduled side's message; Start Match starts there."""
    clan = None
    for side in [side for side in sides if awaiting_scheduled_start(match, side)]:
        current = await Match.find_one({"_id": match.id})
        if (current is None or current.scheduled_host_clans[side] != clan_tag
                or not awaiting_scheduled_start(current, side) or current.old_msgs[side] is None):
            continue
        clan = clan or await get_publication_clan(coc_client, clan_tag)
        try:
            message = await ctx.channel.fetch_message(current.old_msgs[side])
            if message is None:
                continue
            embed = scheduled_thread_embed(current, side, message)
            set_fields(embed, THREAD_FIELDS, {"**Host Clan**": clan_value(clan)})
            await publish_match_message(
                ctx, current, MatchMessageState.capture(current, side), embed=embed, existing_message=message,
                components=start_components(current, side, show_clan_select=True, scheduled=True),
                replace_thread_controls=True,
            )
        except (ipy.errors.HTTPException, MatchMessagePublicationError):
            logging.exception("Unable to show the stored host clan on match %s, side %s", match.token, side)
            await ctx.send(
                f"{ERROR_EMOJI} The schedule message could not be updated. "
                f"**Start Match** still uses **{clan.name}**, where the bases are stored.",
                ephemeral=True,
            )
