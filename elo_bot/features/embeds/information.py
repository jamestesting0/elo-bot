import logging
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime

import anyio
import interactions as ipy
from aiohttp import ClientError
from pymongo.errors import PyMongoError

from elo_bot.config.ids import BOT_ID, INFO_CHANNEL
from elo_bot.core.season_calendar import SeasonCalendar
from elo_bot.db import DiscordMessageRef, ServerState, StickyMessage
from elo_bot.discord.channels import fetch_existing_channel
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.features.embeds.static import INFORMATION_TITLE, season_dates, static_embed
from elo_bot.features.seasons.ongoing import ongoing_season_calendar
from elo_bot.features.sticky.commands import post_embed_sticky, release_deleted_sticky, sticky_channel_lock


_REFRESH_ERRORS = (PyMongoError, ipy.errors.HTTPException, ClientError, TimeoutError, RuntimeError)


def _is_information(message: ipy.Message, bot_id: int) -> bool:
    return (message.author.id == bot_id and len(message.embeds) == 1
            and message.embeds[0].title == INFORMATION_TITLE
            and any(getattr(button, "custom_id", None) == "readme_button"
                    for row in message.components for button in row.components))


async def _update_dates(message: ipy.Message, dates: str) -> None:
    embed = deepcopy(message.embeds[0])
    _, heading, hall = (embed.description or "").partition("**Hall of Fame**")
    if not heading:
        raise RuntimeError("Elo Information is missing its Hall of Fame section")
    description = f"{dates}\n\n{heading}{hall}"
    if embed.description == description:
        return
    embed.description = description
    if any(file.filename == "elo-kings.png" for file in message.attachments):
        embed.set_image(url="attachment://elo-kings.png")
    await edit_channel_message(message, embed=embed, require_confirmation=True)


class InformationPosts:
    def __init__(self, bot: ipy.Client):
        self.bot = bot
        self._lock = anyio.Lock()
        self._synced: SeasonCalendar | None = None

    async def publish(self, channel, *, sticky: bool) -> bool:
        async with self._lock:
            if sticky:
                await post_embed_sticky(channel, "Elo Information", self.bot)
                return True
            embed, components, file = await static_embed("Elo Information", self.bot)
            sent = await channel.send(embed=embed, components=components, file=file)
            try:
                await ServerState.track_information(DiscordMessageRef(channel=int(channel.id), message=int(sent.id)))
            except (PyMongoError, RuntimeError):
                logging.exception("Could not register Elo Information message %s", sent.id)
                return False
            return True

    async def refresh(self, *, force: bool = False) -> bool:
        async with self._lock:
            try:
                calendar = await ongoing_season_calendar(datetime.now(UTC))
                if not force and calendar == self._synced:
                    return True
                posts = defaultdict(set)
                for ref in (await ServerState.current()).elo_information_posts:
                    posts[ref.channel].add(ref.message)
                channels = {int(s.channel_id or s.id)
                            async for s in StickyMessage.find({"embed_type": "Elo Information"})}
                channels.update(posts)
                if self.bot.user.id == BOT_ID:
                    channels.add(INFO_CHANNEL)
            except _REFRESH_ERRORS:
                self._synced = None
                logging.exception("Could not load Elo Information dates or posts")
                return False

            dates = season_dates(calendar)
            complete = True
            for channel_id in channels:
                try:
                    async with sticky_channel_lock(str(channel_id)):
                        if not await self._refresh_channel(channel_id, posts[channel_id], dates):
                            complete = False
                except _REFRESH_ERRORS:
                    complete = False
                    logging.exception("Could not update Elo Information in channel %s", channel_id)
            self._synced = calendar if complete else None
            return complete

    async def _refresh_channel(self, channel_id: int, regular: set[int], dates: str) -> bool:
        channel = await fetch_existing_channel(self.bot, channel_id)
        if channel is None:
            for message_id in regular:
                await ServerState.forget_information(DiscordMessageRef(channel=channel_id, message=message_id))
            return True
        active = {int(s.message_id) for s in await StickyMessage.for_channel(str(channel_id))
                  if s.embed_type == "Elo Information"}
        if channel_id == INFO_CHANNEL and not regular and not active:
            async for message in channel.history(limit=100):
                if _is_information(message, self.bot.user.id):
                    await ServerState.track_information(DiscordMessageRef(channel=channel_id, message=int(message.id)))
                    regular.add(int(message.id))
                    break
        complete = True
        for message_id in regular | active:
            try:
                message = await channel.fetch_message(message_id, force=True)
                if message is None:
                    if message_id in active:
                        await release_deleted_sticky(str(channel_id), str(message_id), self.bot)
                    if message_id in regular:
                        await ServerState.forget_information(DiscordMessageRef(channel=channel_id, message=message_id))
                elif _is_information(message, self.bot.user.id):
                    await _update_dates(message, dates)
            except _REFRESH_ERRORS:
                complete = False
                logging.exception("Could not update Elo Information message %s in %s", message_id, channel_id)
        return complete
