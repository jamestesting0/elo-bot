from inspect import getdoc
from typing import Final, assert_never

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.checks import may_pass
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.interactions import reply_privately


FALLBACK_DESCRIPTION: Final = "No description available."
CONTEXT_MENUS: Final = "Context Menus"


class HelpCommands(ipy.Extension):
    def __init__(self, bot: ipy.Client) -> None:
        self.bot = bot

    async def _categories(self, ctx: ipy.BaseContext) -> dict[str, dict[str, str]]:
        """The commands the caller can run, by category; a category with none is left out."""
        categories: dict[str, dict[str, str]] = {}
        outcomes: dict[object, bool] = {}
        for command in self.bot.application_commands:
            if not self._registered_here(command, ctx) or not await self._may_run(command, ctx, outcomes):
                continue
            match command:
                case ipy.SlashCommand():
                    root = str(command.name)
                    category = root.replace("-", " ").title()
                    path = f"/{command.resolved_name}"
                    description = str(command.sub_cmd_description if command.is_subcommand else command.description)
                    categories.setdefault(category, {}).setdefault(
                        path, description if description not in {"", "None", "No Description Set"} else FALLBACK_DESCRIPTION
                    )
                case ipy.ContextMenu():
                    category = CONTEXT_MENUS
                    path = f"{command.type.name.title()}: {command.name}"
                    callback = getattr(command.callback, "func", command.callback)
                    description = getdoc(callback) or FALLBACK_DESCRIPTION
                    categories.setdefault(category, {}).setdefault(path, description)
                case unexpected:
                    assert_never(unexpected)

        ordered = sorted(category for category in categories if category not in {"Match", CONTEXT_MENUS})
        if "Match" in categories:
            ordered.insert(0, "Match")
        if CONTEXT_MENUS in categories:
            ordered.append(CONTEXT_MENUS)
        return {category: categories[category] for category in ordered}

    @staticmethod
    def _registered_here(command: ipy.InteractionCommand, ctx: ipy.BaseContext) -> bool:
        """Whether Discord offers the command where `/help` runs: a guild command only in its guilds, and only a
        global command allowed in DMs in a DM."""
        if not ctx.guild_id:
            return ipy.GLOBAL_SCOPE in command.scopes and any(
                context in command.contexts for context in (ipy.ContextType.BOT_DM, ipy.ContextType.PRIVATE_CHANNEL))
        return ipy.GLOBAL_SCOPE in command.scopes or int(ctx.guild_id) in {
            int(scope) for scope in command.scopes if scope != ipy.GLOBAL_SCOPE}

    @staticmethod
    async def _may_run(command: ipy.InteractionCommand, ctx: ipy.BaseContext, outcomes: dict[object, bool]) -> bool:
        checks = [*command.checks, *(command.extension.extension_checks if command.extension else [])]
        for check in checks:
            if not await may_pass(check, ctx, outcomes):
                return False
        return True

    @staticmethod
    def _page(category: str, commands: dict[str, str]) -> ipy.Embed:
        description = "\n".join(f"`{path}` — {command_description}" for path, command_description in commands.items())
        embed = ipy.Embed(title=f"**{category}**", description=description, color=embed_color())
        embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
        return embed

    @staticmethod
    def _menu(categories: dict[str, dict[str, str]], selected: str) -> ipy.StringSelectMenu:
        return ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=category, value=category, default=category == selected)
              for category in categories),
            placeholder="📖 Select a command category",
            custom_id="help_category_select",
        )

    @ipy.slash_command(name="help", description="Show the command manual")
    async def help(self, ctx: ipy.SlashContext) -> None:
        # The checks below can look up thread membership; Discord needs an answer within 3 seconds.
        await ctx.defer(ephemeral=True)
        categories = await self._categories(ctx)
        selected = "Match" if "Match" in categories else next(iter(categories))
        await ctx.send(
            embed=self._page(selected, categories[selected]),
            components=self._menu(categories, selected),
            ephemeral=True,
        )

    @ipy.component_callback("help_category_select")
    async def help_category_select(self, ctx: ipy.ComponentContext) -> None:
        if str(ctx.message.interaction.user.id) != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        categories = await self._categories(ctx)
        selected = ctx.values[0]
        if selected not in categories:
            await reply_privately(ctx, f"{ERROR_EMOJI} That help category is unavailable.")
            return

        await ctx.edit_origin(
            embed=self._page(selected, categories[selected]),
            components=self._menu(categories, selected),
        )
