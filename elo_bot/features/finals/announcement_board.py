"""Edits of the scoreboard image on a Final match's announcement in the Final channel."""
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from weakref import WeakValueDictionary

import anyio
import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.presentation import RED_COLOR
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.discord.files import memory_file
from elo_bot.features.matches.messages import (
    link_rows,
    mark_match_message_ended,
    match_message_embeds,
    match_title,
    match_title_parts,
)

SCOREBOARD_FILE = "scoreboard.png"
# The board each match's announcement last showed, so unchanged scores cost no render or edit.
SHOWN_BOARDS: dict[PydanticObjectId, str] = {}
_BOARD_LOCKS: WeakValueDictionary[str, anyio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def board_lock(match_id: PydanticObjectId | str) -> AsyncIterator[None]:
    """Serialize edits of one announcement's board.

    Always the innermost lock: callers may already hold the match or publication lock, and nothing else is
    acquired while it is held, so it cannot join a lock cycle.
    """
    lock = _BOARD_LOCKS.setdefault(str(match_id), anyio.Lock())
    async with lock:
        yield


def shows_scoreboard(message: ipy.Message) -> bool:
    """Whether the announcement still shows a board; rebuilding its embed elsewhere drops the image.

    Discord may echo the image URL as ``attachment://scoreboard.png``, so the attachment is not matched by ID.
    """
    has_image = bool(message.embeds) and message.embeds[0].image is not None
    return has_image and any(item.filename == SCOREBOARD_FILE for item in message.attachments)


async def attach_scoreboard(message: ipy.Message, rendered: bytes, *, ended: bool) -> None:
    """Replace the announcement's image; an ended board also closes the announcement."""
    embeds = deepcopy(message.embeds) or [ipy.Embed()]
    if ended:
        code, _ = match_title_parts(embeds[0].title)
        embeds[0].title = match_title("**Match Ended**", code)
        embeds[0].color = RED_COLOR
        # Discord can display an embedded attachment twice after a message edit.
        embeds[0].image = None
    else:
        embeds[0].set_image(url=f"attachment://{SCOREBOARD_FILE}")
    await edit_channel_message(
        message, embeds=match_message_embeds(embeds), attachments=[],
        file=memory_file(rendered, SCOREBOARD_FILE), require_confirmation=True,
        # An ended match keeps only its link buttons, such as Watch.
        **({"components": link_rows(message.components)} if ended else {}),
    )


async def end_announcement(bot: ipy.Client, channel: ipy.GuildText, message_id: int,
                           match_id: PydanticObjectId, *, description: str | None = None) -> None:
    """Close a Final announcement; a live board still on it is removed rather than shown as the result.

    A played result's final board, once published, has already closed the announcement.
    """
    async with board_lock(match_id):
        message = await channel.fetch_message(message_id)
        if message is None or message.author.id != bot.user.id:
            return
        _, status = match_title_parts(message.embeds[0].title) if message.embeds else (None, None)
        if status == "**Match Ended**" or not any(item.filename == SCOREBOARD_FILE for item in message.attachments):
            await mark_match_message_ended(message, clear_controls=True, description=description)
            return
        embeds = deepcopy(message.embeds)
        code, _ = match_title_parts(embeds[0].title)
        embeds[0].title = match_title("**Match Ended**", code)
        embeds[0].color = RED_COLOR
        embeds[0].image = None
        if description is not None:
            embeds[0].description = description
        await edit_channel_message(message, embeds=match_message_embeds(embeds), attachments=[],
                                   components=link_rows(message.components))
        SHOWN_BOARDS.pop(match_id, None)
