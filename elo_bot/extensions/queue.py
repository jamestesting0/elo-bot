import asyncio
import logging
import re

import interactions as ipy
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.config.emojis import IMPORTANT_EMOJI
from elo_bot.config.ids import GUILD_IDS, LVL1_ROLES
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.decorators import ignore_repeated_clicks
from elo_bot.discord.interactions import reply_privately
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

    @base.subcommand(sub_cmd_name="view", sub_cmd_description="View the current queue and match-making")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def queue_view(self, ctx: ipy.SlashContext, hidden: bool = True):
        await ctx.defer(ephemeral=hidden)
        embed, components = await self._queue_view(ctx)
        await ctx.send(embed=embed, components=components, ephemeral=hidden)

    @ipy.component_callback(re.compile(r"^queue_matchmaking\|(enable|disable)$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ignore_repeated_clicks
    async def queue_matchmaking_toggle(self, ctx: ipy.ComponentContext):
        # The button names the state it sets, so a second manager's older view cannot flip it back by accident.
        disabled = ctx.custom_id.split("|")[1] == "disable"
        # The redraw fetches every queued member, which can outlast the interaction's three seconds.
        await ctx.defer(edit_origin=True)
        async with QUEUE_OPERATION_LOCK:
            changed = await ServerState.set_queue_disabled(disabled)
        # A view drawn before another manager's change shows the current state instead of flipping it back.
        content = "" if changed else f"{IMPORTANT_EMOJI} This changed since the panel opened."
        try:
            embed, components = await self._queue_view(ctx)
            await ctx.edit_origin(content=content, embed=embed, components=components)
        except ipy.errors.HTTPException as error:
            if not changed:
                raise
            # The setting is saved; only this view is stale, so say so instead of reporting a failure.
            logging.warning("Queue view redraw after the match-making toggle failed: %s", type(error).__name__)
            await reply_privately(ctx, f"{IMPORTANT_EMOJI} Match-making is now "
                                       f"{'disabled' if disabled else 'enabled'}, but this view could not refresh. "
                                       "Run `/queue view` to see it.")

    async def _queue_view(self, ctx: ipy.InteractionContext) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
        enabled = not (await ServerState.current()).queue_disabled
        embed = ipy.Embed(
            title="**Queue**",
            description=f"**Match-making:** {'Enabled' if enabled else 'Disabled'}",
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

        toggle = ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                            label="Disable Match-making" if enabled else "Enable Match-making",
                            custom_id=f"queue_matchmaking|{'disable' if enabled else 'enable'}")
        return embed, [ipy.ActionRow(toggle)]

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Queue commands loaded")
