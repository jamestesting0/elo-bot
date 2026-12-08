import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

import elo_bot.extensions.help as help_module
from elo_bot.config.ids import GUILD_IDS, LVL1_ROLES, LVL2_ROLES
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.checks import has_any, has_any_id
from elo_bot.extensions.help import HelpCommands
from elo_bot.extensions.raid import RaidCommands
from elo_bot.extensions.self_service import SelfCommands
from tests._contexts import private_reply, private_reply_context

STAFF_ID = 77
THREAD_MEMBER = 55
OTHER_GUILD = 1234
thread_lookups: list[int] = []


async def in_match_thread(ctx) -> bool:
    """Stands in for the /self eligibility check: membership of the automatic match thread, asked of Discord."""
    thread_lookups.append(int(ctx.author.id))
    return int(ctx.author.id) == THREAD_MEMBER


def slash_command(
    name: str,
    description: str,
    group_name: str | None = None,
    subcommand_name: str | None = None,
    **registration,
) -> ipy.SlashCommand:
    return ipy.SlashCommand(
        name=name,
        description=description,
        group_name=group_name,
        group_description="Group commands",
        sub_cmd_name=subcommand_name,
        sub_cmd_description=description,
        **registration,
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
        checked(slash_command("self", "Store a result", "result", "store"),
                has_any(ipy.has_any_role(*LVL2_ROLES), in_match_thread)),
        checked(slash_command("base", "Add a base", subcommand_name="add"),
                has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(STAFF_ID))),
    ]


def with_roles(context: MagicMock, roles=()) -> MagicMock:
    context.author.has_role = MagicMock(side_effect=lambda role: role in roles)
    return context


def help_context(user_id: int = 41, roles=(), guild_id: int | None = GUILD_IDS[0]) -> MagicMock:
    context = MagicMock(spec=ipy.SlashContext)
    context.author.id = user_id
    context.guild_id = guild_id
    context.send = AsyncMock()
    return with_roles(context, roles)


def component_context(user_id: int, category: str, roles=()) -> MagicMock:
    context = with_roles(MagicMock(spec=ipy.ComponentContext), roles)
    context.author.id = user_id
    context.guild_id = GUILD_IDS[0]
    context.values = [category]
    context.message = SimpleNamespace(interaction=SimpleNamespace(user=SimpleNamespace(id=41)))
    context.edit_origin = AsyncMock()
    context.send = AsyncMock()
    return private_reply_context(context)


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
        await self.cog.help.callback.func(self.cog, context)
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
            await self.cog.help_category_select.callback.func(self.cog, selection)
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
        await self.cog.help_category_select.callback.func(self.cog, context)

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
        await self.cog.help_category_select.callback.func(self.cog, context)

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
            selection.guild_id = context.guild_id
            selection.message.interaction.user.id = context.author.id
            await self.cog.help_category_select.callback.func(self.cog, selection)
            pages[option.value] = [line.split("`")[1] for line in
                                   selection.edit_origin.await_args.kwargs["embed"].description.splitlines()]
        return pages

    async def test_manual_lists_only_commands_the_callers_roles_allow(self) -> None:
        self.cog.bot.application_commands = gated_roster()
        self_commands = ["/self host live", "/self result store"]
        cases = {
            "player": (help_context(), {"Match": ["/match queue"]}),
            "player in the match thread": (help_context(THREAD_MEMBER), {
                "Match": ["/match queue"], "Self": self_commands}),
            "whitelisted staff": (help_context(STAFF_ID), {"Match": ["/match queue"], "Base": ["/base add"]}),
            "level 2": (help_context(roles=LVL2_ROLES[-1:]), {
                "Match": ["/match queue", "/match autowin"], "Self": self_commands}),
            "level 1": (help_context(roles=LVL1_ROLES[:1]), {
                "Match": ["/match queue", "/match autowin"], "Base": ["/base add"], "Data": ["/data reset elo"],
                "Self": self_commands}),
        }
        for caller, (context, expected) in cases.items():
            with self.subTest(caller=caller):
                self.assertEqual(list((await self.manual(context)).items()), list(expected.items()))

    async def test_thread_membership_is_asked_once_per_page_for_every_self_command(self) -> None:
        self.cog.bot.application_commands = gated_roster()
        thread_lookups.clear()

        await self.cog.help.callback.func(self.cog, help_context(THREAD_MEMBER))

        self.assertEqual(thread_lookups, [THREAD_MEMBER])

    async def test_self_commands_ask_discord_whether_the_caller_is_in_the_match_thread(self) -> None:
        self.cog.bot.application_commands = [slash_command("help", "Show the command manual"),
                                             SelfCommands.self_host_live, SelfCommands.self_host_war]
        member = AsyncMock(side_effect=lambda _bot, user_id: user_id == str(THREAD_MEMBER))
        with patch("elo_bot.extensions.self_service.is_automatic_thread_member", new=member):
            self.assertEqual(await self.manual(help_context()), {"Help": ["/help"]})
            member.reset_mock()
            context = help_context(THREAD_MEMBER)
            await self.cog.help.callback.func(self.cog, context)
            member.assert_awaited_once_with(context.bot, str(THREAD_MEMBER))
            self.assertEqual(await self.manual(help_context(THREAD_MEMBER)),
                             {"Help": ["/help"], "Self": ["/self host live", "/self host war"]})

    async def test_an_unreadable_match_thread_hides_self_without_breaking_the_manual(self) -> None:
        self.cog.bot.application_commands = [slash_command("help", "Show the command manual"),
                                             SelfCommands.self_host_live]
        for error in (ipy.errors.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"code": 10003}),
                      ipy.errors.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50001}),
                      ipy.errors.DiscordError(SimpleNamespace(status=503, reason="Unavailable"))):
            with self.subTest(type(error).__name__), \
                    patch("elo_bot.extensions.self_service.is_automatic_thread_member",
                          new=AsyncMock(side_effect=error)), self.assertLogs(level="WARNING"):
                self.assertEqual(await self.manual(help_context(THREAD_MEMBER)), {"Help": ["/help"]})

    async def test_an_unconfirmed_thread_membership_does_not_offer_self_commands(self) -> None:
        self.cog.bot.application_commands = [slash_command("help", "Show the command manual"),
                                             SelfCommands.self_host_live]
        ctx = help_context(THREAD_MEMBER)
        ctx.bot.http.request = AsyncMock(return_value=None)

        await self.cog.help.callback.func(self.cog, ctx)

        ctx.bot.http.request.assert_awaited_once()
        self.assertEqual(["Help"], [option.label for option in menu_from(ctx).options])
        self.assertEqual("`/help` — Show the command manual", ctx.send.await_args.kwargs["embed"].description)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_manual_lists_only_commands_registered_where_it_runs(self) -> None:
        self.cog.bot.application_commands = [
            slash_command("match", "Join the queue", subcommand_name="queue"),
            slash_command("tokens", "Show tokens", subcommand_name="balance", scopes=GUILD_IDS),
            slash_command("final", "Open the Final", subcommand_name="dashboard", scopes=[OTHER_GUILD]),
            slash_command("ban", "Ban a member", dm_permission=False),
            RaidCommands.delete_post_message_command,
        ]
        cases = {
            "main guild": (GUILD_IDS[0], {"Match": ["/match queue"], "Ban": ["/ban"], "Tokens": ["/tokens balance"],
                                          "Context Menus": ["Message: Delete Post"]}),
            "other guild": (OTHER_GUILD, {"Match": ["/match queue"], "Ban": ["/ban"],
                                          "Final": ["/final dashboard"]}),
            "direct message": (None, {"Match": ["/match queue"]}),
        }
        for place, (guild_id, expected) in cases.items():
            with self.subTest(place):
                self.assertEqual(list((await self.manual(help_context(guild_id=guild_id))).items()),
                                 list(expected.items()))

    async def test_selector_refuses_a_category_the_caller_cannot_open(self) -> None:
        self.cog.bot.application_commands = gated_roster()
        context = component_context(41, "Data")

        await self.cog.help_category_select.callback.func(self.cog, context)

        context.edit_origin.assert_not_awaited()
        context.send.assert_not_awaited()
        self.assertEqual(private_reply(context), f"{help_module.ERROR_EMOJI} That help category is unavailable.")

    async def test_help_and_its_selector_acknowledge_before_the_thread_lookup(self) -> None:
        # Discord fails an interaction not answered within 3 seconds; the membership lookup can take longer.
        self.cog.bot.application_commands = [slash_command("help", "Show the command manual"),
                                             SelfCommands.self_host_live]
        for label, context, run, acknowledgement in (
                ("/help", help_context(THREAD_MEMBER), self.cog.help, {"ephemeral": True}),
                ("selector", component_context(41, "Help"), self.cog.help_category_select, {"edit_origin": True}),
        ):
            with self.subTest(label):
                release, reached = asyncio.Event(), asyncio.Event()

                async def stalled_lookup(*_args) -> bool:
                    reached.set()
                    await release.wait()
                    return False

                with patch("elo_bot.extensions.self_service.is_automatic_thread_member", new=stalled_lookup):
                    task = asyncio.create_task(run.callback.func(self.cog, context))
                    await reached.wait()
                    context.defer.assert_awaited_once_with(**acknowledgement)
                    release.set()
                    await task


if __name__ == "__main__":
    unittest.main()
