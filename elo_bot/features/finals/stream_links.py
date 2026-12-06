"""The Watch button a helper adds to a Final match's announcement with the Stream Link message command."""
import logging

import anyio
import interactions as ipy
import validators
from aiohttp import ClientError
from beanie import PydanticObjectId

from elo_bot.core.finals import FinalError, is_final_match
from elo_bot.db import EloFinal, Match
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.discord.channels import ChannelLookupUnverified, fetch_existing_channel
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.features.finals.announcement_board import board_lock
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.matches.messages import link_rows, with_watch_button

STREAM_FIELD = "stream"
# Discord rejects a link button whose URL is longer.
MAX_URL_LENGTH = 512


async def finished_match_stream_url(bot: ipy.Client, final: EloFinal, result: FinalMatchResult) -> str | None:
    if result.stream_archive is not None:
        return result.stream_archive.url
    if not result.source_match_id:
        return None
    source = await Match.get(PydanticObjectId(result.source_match_id))
    if source is not None:
        return source.stream_url
    refreshed = await FinalMatchResult.get(result.id)
    if refreshed is not None and refreshed.stream_archive is not None:
        return refreshed.stream_archive.url
    progress = final.result_progress.get(result.id.replace(".", "_"))
    if progress is None or not progress.public_message_id:
        return None
    try:
        with anyio.fail_after(5):
            channel = await fetch_existing_channel(bot, final.channel_id)
            message = await channel.fetch_message(int(progress.public_message_id), force=True) if channel else None
    except (ipy.errors.HTTPException, ChannelLookupUnverified, ClientError, TimeoutError, OSError):
        logging.getLogger(__name__).debug("Could not read Watch from Final result %s", result.id, exc_info=True)
        return None
    if message is None or message.author.id != bot.user.id:
        return None
    return next((button.url for row in link_rows(message.components) for button in row.components
                 if button.label == "Watch"), None)


async def announced_match(bot: ipy.Client, message: ipy.Message) -> Match:
    """The current Final match that ``message`` announces."""
    match = await Match.find_one({"msg": str(message.id)})
    if match is None or not is_final_match(match) or message.author.id != bot.user.id:
        raise FinalError("Use this on an Elo Final match post.")
    if match.final_superseded:
        raise FinalError("This match was replaced. Use its current post.")
    return match


def stream_link_form(match: Match) -> ipy.Modal:
    return ipy.Modal(
        ipy.ShortText(label="Stream link", custom_id=STREAM_FIELD, value=match.stream_url or ipy.MISSING,
                      placeholder="https://twitch.tv/…", required=False, max_length=MAX_URL_LENGTH),
        title=f"{match.final_node_id} · Stream Link", custom_id=f"finalstream|{match.id}",
    )


def parse_stream_link(value: str) -> str | None:
    """A link to save, or None to remove the button."""
    url = value.strip()
    if not url:
        return None
    if not url.startswith(("https://", "http://")) or validators.url(url) is not True:
        raise FinalError("Enter a full link, e.g. https://twitch.tv/name.")
    return url


async def save_stream_link(bot: ipy.Client, match_id: str, url: str | None) -> bool:
    """Save the link and show it on the announcement; False when the announcement is gone."""
    match = await Match.get(PydanticObjectId(match_id))
    if match is None or not is_final_match(match) or match.final_superseded:
        raise FinalError("This match was replaced. Use its current post.")
    # The match lock keeps a start or end from republishing the post's buttons while this edit runs.
    async with match_message_lock(match.thread):
        saved = await Match.get_pymongo_collection().update_one(
            {"_id": match.id, "final_superseded": {"$ne": True}}, {"$set": {"stream_url": url}},
        )
        if not saved.matched_count:
            raise FinalError("This match is unavailable.")
        channel = await bot.fetch_channel(match.routing_channel_id) if match.msg else None
        async with board_lock(match.id):
            message = await channel.fetch_message(int(match.msg)) if channel else None
            if message is None:
                return False
            await edit_channel_message(message, components=with_watch_button(message.components, url),
                                       require_confirmation=True)
    return True
