import interactions as ipy
from beanie import PydanticObjectId
from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.ids import FINAL_CHANNEL, GUILD_IDS, LVL1_ROLES, MATCH_CHANNEL
from elo_bot.core.match_results import is_match_decided
from elo_bot.db import EloFinal, Match
from elo_bot.features.matches.thread_cleanup import delete_thread_after_confirmation, reconcile_deleted_thread


class ThreadCommands(ipy.Extension):
    def __init__(self, bot):
        self.bot: ipy.Client = bot

    base = ipy.SlashCommand(name="thread", description="", scopes=GUILD_IDS)

    @base.subcommand(sub_cmd_name="delete", sub_cmd_description="Delete a thread")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def thread_delete(self, ctx: ipy.SlashContext):
        await ctx.defer(ephemeral=True)

        if not ctx.channel.parent_channel:
            await ctx.send(f"{ERROR_EMOJI} This is not a thread!", ephemeral=True)
            return

        if "🔴" not in ctx.channel.name and int(ctx.channel.parent_channel.id) in {MATCH_CHANNEL, FINAL_CHANNEL}:
            match = await Match.find_one(Match.thread == str(ctx.channel.id))
            final = await EloFinal.get(PydanticObjectId(match.final_id)) if match and match.final_id else None
            # The 🔴 rename can lag or fail, so a decided match is finished either way. Superseded or replaced
            # attempts never turn red, so an ended or cancelled Final releases them all.
            if (match is None or not is_match_decided(match)) and (final is None or final.active):
                await ctx.send(f"{ERROR_EMOJI} The match is not yet finished!", ephemeral=True)
                return

        await delete_thread_after_confirmation(self.bot, ctx)

    @ipy.listen(ipy.events.ThreadDelete)
    async def on_thread_delete(self, event: ipy.events.ThreadDelete):
        # interactions.py dispatches a Thread object when cached, otherwise the raw snowflake ID.
        thread_id = getattr(event.thread, "id", event.thread)
        if not thread_id:
            return

        await reconcile_deleted_thread(self.bot, str(thread_id))

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Thread commands loaded")
