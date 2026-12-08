import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import interactions as ipy

import elo_bot.extensions.help as help_module
from elo_bot.config.ids import LVL1_ROLES, LVL2_ROLES
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.checks import depends_on_context, has_any, has_any_id
from elo_bot.extensions.help import HelpCommands
from elo_bot.extensions.raid import RaidCommands

STAFF_ID = 77


@depends_on_context
async def in_match_thread(_ctx) -> bool:
    raise AssertionError("/help must not judge a check that depends on the channel or match")


def slash_command(
    name: str,
    description: str,
    group_name: str | None = None,
    subcommand_name: str | None = None,
) -> ipy.SlashCommand:
    return ipy.SlashCommand(
        name=name,
        description=description,
        group_name=group_name,
        group_description="Group commands",
        sub_cmd_name=subcommand_name,
        sub_cmd_description=description,
    )


def checked(command: ipy.SlashCommand, check) -> ipy.SlashCommand:
    command.checks.append(check)
    return command


def command_roster() -> list[ipy.SlashCommand | ipy.ContextMenu]:
    return [
        slash_command("leaderboard", "Show rankings"),
        slash_command("help", "Show the command manual"),
        slash_command("match", "Start a match"),
        slash_command("match", "Store a result", "result", "store"),
        slash_command("queue", ""),
        slash_command("match", "Store a result", "result", "store"),
        RaidCommands.delete_post_message_command,
    ]


def gated_roster() -> list[ipy.SlashCommand]:
    """Commands behind each kind of check the bot uses."""
    return [
        slash_command("match", "Join the queue", subcommand_name="queue"),
        checked(slash_command("match", "Force a result", subcommand_name="autowin"), ipy.has_any_role(*LVL2_ROLES)),
        checked(slash_command("data", "Reset Elo", "reset", "elo"), ipy.has_any_role(*LVL1_ROLES)),
        checked(slash_command("self", "Host a live match", "host", "live"),
                has_any(ipy.has_any_role(*LVL2_ROLES), in_match_thread)),
        checked(slash_command("base", "Add a base", subcommand_name="add"),
                has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(STAFF_ID))),
    ]


def with_roles(context: MagicMock, roles=()) -> MagicMock:
    context.author.has_role = MagicMock(side_effect=lambda role: role in roles)
    return context


def help_context(user_id: int = 41, roles=()) -> MagicMock:
    context = MagicMock(spec=ipy.SlashContext)
    context.author.id = user_id
    context.send = AsyncMock()
    return with_roles(context, roles)


def component_context(user_id: int, category: str, roles=()) -> MagicMock:
    context = with_roles(MagicMock(spec=ipy.ComponentContext), roles)
    context.author.id = user_id
    context.values = [category]
    context.message = SimpleNamespace(interaction=SimpleNamespace(user=SimpleNamespace(id=41)))
    context.edit_origin = AsyncMock()
    context.send = AsyncMock()
    return context


def menu_from(context: MagicMock) -> ipy.StringSelectMenu:
    return context.send.await_args.kwargs["components"]


class TestHelpCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.bot.application_commands = command_roster()
        self.cog = HelpCommands(self.bot)

    async def test_help_renders_match_first_and_every_source_path_once(self) -> None:
        # Given: slash commands from several categories, duplicate scopes, and a context menu
        context = help_context()

        # When: the command manual is opened and every emitted category is selected
        await self.cog.help.callback(context)
        self.assertTrue(context.send.await_args.kwargs["ephemeral"])
        embed = context.send.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "**Match**")
        self.assertEqual(embed.color, help_module.embed_color())
        self.assertEqual(embed.footer.text, FOOTER_TEXT)
        self.assertEqual(menu_from(context).placeholder, "📖 Select a command category")
        self.assertEqual(
            [option.value for option in menu_from(context).options if option.default], ["Match"],
        )
        categories = [option.value for option in menu_from(context).options]
        pages = []
        for category in categories:
            selection = component_context(41, category)
            await self.cog.help_category_select.callback(selection)
            embed = selection.edit_origin.await_args.kwargs["embed"]
            self.assertEqual(embed.title, f"**{category}**")
            pages.append(embed)

        # Then: Match is first and every source command path appears on exactly one category page
        self.assertEqual(categories[0], "Match")
        self.assertEqual(categories, ["Match", "Help", "Leaderboard", "Queue", "Context Menus"])
        rendered_paths = [
            line.split("`")[1]
            for embed in pages
            for line in embed.description.splitlines()
        ]
        self.assertCountEqual(
            rendered_paths,
            ["/match", "/match result store", "/help", "/leaderboard", "/queue", "Message: Delete Post"],
        )

    async def test_registered_selector_replaces_the_original_category_page(self) -> None:
        # Given: the manual's original author selects Leaderboard
        context = component_context(41, "Leaderboard")

        # When: the registered component callback is invoked directly
        await self.cog.help_category_select.callback(context)

        # Then: the original response is edited with the selected page and one default option
        context.edit_origin.assert_awaited_once()
        self.assertEqual(context.edit_origin.await_args.kwargs["embed"].title, "**Leaderboard**")
        options = context.edit_origin.await_args.kwargs["components"].options
        self.assertEqual([option.value for option in options if option.default], ["Leaderboard"])
        context.send.assert_not_awaited()

    async def test_selector_rejects_a_different_user_without_editing(self) -> None:
        # Given: a different Discord user selects an existing help category
        context = component_context(99, "Queue")

        # When: the fixed component callback receives the foreign interaction
        await self.cog.help_category_select.callback(context)

        # Then: the denial is ephemeral and the manual remains unchanged
        context.send.assert_awaited_once()
        self.assertTrue(context.send.await_args.kwargs["ephemeral"])
        context.edit_origin.assert_not_awaited()


    async def manual(self, context: MagicMock) -> dict[str, list[str]]:
        """Every page the caller can open: category -> command paths."""
        await self.cog.help.callback.func(self.cog, context)
        pages = {}
        for option in menu_from(context).options:
            selection = component_context(int(context.author.id), option.value)
            selection.author.has_role = context.author.has_role
            selection.message.interaction.user.id = context.author.id
            await self.cog.help_category_select.callback.func(self.cog, selection)
            pages[option.value] = [line.split("`")[1] for line in
                                   selection.edit_origin.await_args.kwargs["embed"].description.splitlines()]
        return pages

    async def test_manual_lists_only_commands_the_callers_roles_allow(self) -> None:
        self.cog.bot.application_commands = gated_roster()
        cases = {
            "player": (help_context(), {"Match": ["/match queue"], "Self": ["/self host live"]}),
            "whitelisted staff": (help_context(STAFF_ID), {
                "Match": ["/match queue"], "Base": ["/base add"], "Self": ["/self host live"]}),
            "level 2": (help_context(roles=LVL2_ROLES[-1:]), {
                "Match": ["/match queue", "/match autowin"], "Self": ["/self host live"]}),
            "level 1": (help_context(roles=LVL1_ROLES[:1]), {
                "Match": ["/match queue", "/match autowin"], "Base": ["/base add"], "Data": ["/data reset elo"],
                "Self": ["/self host live"]}),
        }
        for caller, (context, expected) in cases.items():
            with self.subTest(caller=caller):
                self.assertEqual(list((await self.manual(context)).items()), list(expected.items()))

    async def test_selector_refuses_a_category_the_caller_cannot_open(self) -> None:
        self.cog.bot.application_commands = gated_roster()
        context = component_context(41, "Data")

        await self.cog.help_category_select.callback.func(self.cog, context)

        context.edit_origin.assert_not_awaited()
        context.send.assert_awaited_once_with(f"{help_module.ERROR_EMOJI} That help category is unavailable.",
                                              ephemeral=True)


if __name__ == "__main__":
    unittest.main()
