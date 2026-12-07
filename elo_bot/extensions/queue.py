import asyncio

import interactions as ipy
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.config.ids import GUILD_IDS, LVL1_ROLES
from elo_bot.config.emojis import SUCCESS_EMOJI
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.members import member_guild
from elo_bot.db import Queue, ServerState
from elo_bot.features.queue.policy import QUEUE_MATCH_RANGES, QUEUE_OPERATION_LOCK, QUEUE_TIER_NAMES, QUEUE_TIERS

FIELD_VALUE_LIMIT = 1024


def fit_field_lines(lines: list[str]) -> str:
    """Join lines into one embed field value, ending with an exact count of the lines that did not fit."""
    value = "\n".join(lines)
    if len(value) <= FIELD_VALUE_LIMIT:
        return value
    shown: list[str] = []
    for line in lines:
        remainder = f"*…and {len(lines) - len(shown) - 1} more*"
        if len("\n".join([*shown, line, remainder])) > FIELD_VALUE_LIMIT:
            break
        shown.append(line)
    return "\n".join([*shown, f"*…and {len(lines) - len(shown)} more*"])


class QueueCommands(ipy.Extension):
    def __init__(self, bot):
        self.bot: ipy.Client = bot

    base = ipy.SlashCommand(name="queue", description="", scopes=GUILD_IDS)

    @base.subcommand(sub_cmd_name="view", sub_cmd_description="View the current queue")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def queue_view(self, ctx: ipy.SlashContext, hidden: bool = True):
        await ctx.defer(ephemeral=hidden)

        embed = ipy.Embed(
            title="**Queue**",
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color()
        )

        for tier in QUEUE_TIERS:
            lines = []
            queue = await Queue.find_one(Queue.tier == tier, fetch_links=True, nesting_depth=1)
            if queue and queue.players:
                guild = await member_guild(ctx)
                members = await asyncio.gather(*(guild.fetch_member(player.user_id) for player in queue.players))
                for player, user in zip(queue.players, members):
                    line = f"{mention_user(user, player.user_id)} `{player.elo}`"
                    entered_at = queue.entered_at.get(str(player.user_id))
                    if entered_at is not None:
                        line += f" · <t:{int(entered_at)}:R>"
                    lines.append(line)

            embed.add_field(name=f"**Tier {tier} · {QUEUE_TIER_NAMES[tier]} · ±{QUEUE_MATCH_RANGES[tier]} Elo**",
                            value=fit_field_lines(lines) if lines else "This queue is empty...")

        await ctx.send(embed=embed, ephemeral=hidden)

    @base.subcommand(sub_cmd_name="enable", sub_cmd_description="Enable match-making")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def queue_enable(self, ctx: ipy.SlashContext):
        await ctx.defer(ephemeral=True)
        async with QUEUE_OPERATION_LOCK:
            await ServerState.update_fields(queue_disabled=False)

        await ctx.send(f"{SUCCESS_EMOJI} Match-making is now **enabled**!", ephemeral=True)

    @base.subcommand(sub_cmd_name="disable", sub_cmd_description="Disable match-making")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def queue_disable(self, ctx: ipy.SlashContext):
        await ctx.defer(ephemeral=True)
        async with QUEUE_OPERATION_LOCK:
            await ServerState.update_fields(queue_disabled=True)

        await ctx.send(f"{SUCCESS_EMOJI} Match-making is now **disabled**!", ephemeral=True)

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Queue commands loaded")
