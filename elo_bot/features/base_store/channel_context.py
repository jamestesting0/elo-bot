from dataclasses import dataclass

import interactions as ipy
from elo_bot.discord.message_edits import edit_channel_message
from pydantic import JsonValue


@dataclass(frozen=True, slots=True)
class ScheduledBaseStoreContext:
    """Publish scheduled storage through the normal controls without an interaction token."""
    bot: ipy.Client
    channel: ipy.ThreadChannel

    @property
    def channel_id(self) -> int:
        return int(self.channel.id)

    async def send(self, content: str | None = None, *, embed: ipy.Embed | None = None,
                   components: list[ipy.Button] | None = None, ephemeral: bool = False) -> ipy.Message:
        return await self.channel.send(content=content, embed=embed, components=components or [])

    async def edit(self, message: ipy.Message, *,
                   embed: ipy.Embed | dict[str, JsonValue] | list[dict[str, JsonValue]],
                   components: list[ipy.Button]) -> ipy.Message:
        return await edit_channel_message(message, embed=embed, components=components)
