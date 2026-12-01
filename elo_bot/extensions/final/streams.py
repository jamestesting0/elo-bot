import re

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import GUILD_IDS, LVL2_ROLES
from elo_bot.extensions.final.checks import final_action
from elo_bot.features.finals.stream_links import (
    STREAM_FIELD, announced_match, parse_stream_link, save_stream_link, stream_link_form,
)


class Streams:
    @ipy.message_context_menu(name="Stream Link", scopes=GUILD_IDS)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @final_action
    async def final_stream_link(self, ctx: ipy.ContextMenuContext):
        await ctx.send_modal(stream_link_form(await announced_match(self.bot, ctx.target)))

    @ipy.modal_callback(re.compile(r"^finalstream\|[a-f0-9]{24}$"))
    @final_action
    async def final_stream_link_save(self, ctx: ipy.ModalContext, **response):
        # A modal callback has no role check of its own.
        if not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                           ephemeral=True)
            return
        url = parse_stream_link(response.get(STREAM_FIELD, ""))
        await ctx.defer(ephemeral=True)
        shown = await save_stream_link(self.bot, ctx.custom_id.split("|")[1], url)
        done = "Stream link saved." if url else "Stream link removed."
        if shown:
            await ctx.send(f"{SUCCESS_EMOJI} {done}", ephemeral=True)
        else:
            await ctx.send(f"{IMPORTANT_EMOJI} {done} The match post is gone, so only the bracket's match card shows it.",
                           ephemeral=True)
