"""Who may use the staff controls on a match thread: Submit Result, its form, Host and war Store Result."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.ids import MANAGER_ROLE, STAFF_ROLE
from elo_bot.db import Participant
from elo_bot.extensions.match import MatchCommands
from tests._contexts import private_reply, private_reply_context

FORMER_MODERATOR_ROLE = 1034850287082553414
PERMISSION_REPLY = f"{ERROR_EMOJI} You do not have permission to interact with this component!"


def member(user_id: int, *roles: int) -> MagicMock:
    author = MagicMock(id=user_id)
    author.has_role.side_effect = lambda role: role in roles
    return author


class TestMatchStaffControls(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = MagicMock()
        self.bot.owner.id = 999
        self.bot.fetch_user = AsyncMock(return_value="Player")
        self.cog = MatchCommands(self.bot)
        self.match = MagicMock(
            token="TOKEN", is_war=True, is_autowin=False, final_node_id=None, result_operation=None,
            times=[100, None], hosts=["555", None], old_msgs=[777, None],
            participants=[Participant(user_id="111"), Participant(user_id="222")],
        )
        self.enterContext(patch("elo_bot.extensions.match.results.Match", find_one=AsyncMock(return_value=self.match)))
        self.enterContext(patch("elo_bot.extensions.match.hosting.Match", find_one=AsyncMock(return_value=self.match)))
        self.enterContext(patch("elo_bot.extensions.match.result_store.Match",
                                find_one=AsyncMock(return_value=self.match)))
        for module in ("results", "result_store", "hosting"):
            self.enterContext(patch(f"elo_bot.extensions.match.{module}.is_final_match", return_value=False))
        self.enterContext(patch("elo_bot.extensions.match.result_store.open_run_refusal",
                                new=AsyncMock(return_value=None)))
        self.enterContext(patch("elo_bot.extensions.match.hosting.open_run_refusal",
                                new=AsyncMock(return_value=None)))

    def context(self, kind, author: MagicMock, custom_id: str) -> MagicMock:
        ctx = MagicMock(spec=kind, custom_id=custom_id, send=AsyncMock(), send_modal=AsyncMock())
        ctx.author = author
        ctx.guild = MagicMock()
        ctx.channel.name = "🟢 match"
        ctx.message.id = 777
        ctx.message.embeds = [MagicMock(title="**Match Started**")]
        return ctx

    async def test_staff_buttons_admit_level_two_roles_only(self) -> None:
        # A Moderator could use buttons whose commands they cannot run; a Manager without Staff could not.
        controls = (self.cog.result_submit_button, self.cog.result_submit_modal, self.cog.host_match_button)
        for label, roles, allowed in (
                ("former moderator", (FORMER_MODERATOR_ROLE,), False),
                ("manager without staff", (MANAGER_ROLE,), True),
                ("staff", (STAFF_ROLE,), True),
                ("no role", (), False),
        ):
            for control in controls:
                with self.subTest(label, control=control.callback.func.__name__):
                    ctx = self.context(ipy.ComponentContext, member(300, *roles), "submit_button|TOKEN")
                    self.assertEqual([await check(ctx) for check in control.checks], [allowed])

    async def test_staff_who_play_the_match_are_still_refused(self) -> None:
        staff_player = member(111, STAFF_ROLE)
        ctx = self.context(ipy.ComponentContext, staff_player, "submit_button|TOKEN")
        await self.cog.result_submit_button.callback.func(self.cog, ctx)
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You cannot submit results as one of the players.",
                                          ephemeral=True)
        ctx.send_modal.assert_not_awaited()

        ctx = private_reply_context(self.context(ipy.ComponentContext, staff_player, "match_host|TOKEN|0"))
        await self.cog.host_match_button.callback.func(self.cog, ctx)
        self.assertEqual(private_reply(ctx), f"{ERROR_EMOJI} You cannot host your own matches.")
        self.assertEqual(self.match.hosts, ["555", None])

    async def test_war_store_result_needs_staff_unless_the_player_hosts_that_side(self) -> None:
        # Regression: any thread member without a staff role could store a war side's results.
        outsider = member(300)
        ctx = self.context(ipy.ComponentContext, outsider, "match_result_store|TOKEN|0")
        await self.cog.result_store_button.callback.func(self.cog, ctx)
        ctx.send.assert_awaited_once_with(PERMISSION_REPLY, ephemeral=True)
        ctx.send_modal.assert_not_awaited()

        ctx = self.context(ipy.ModalContext, outsider, "store_modal|TOKEN|0")
        ctx.defer = AsyncMock()
        with patch("elo_bot.extensions.match.result_store.match_message_lock") as lock:
            lock.return_value.__aenter__ = AsyncMock()
            lock.return_value.__aexit__ = AsyncMock(return_value=False)
            await self.cog.result_store_modal.callback.func(self.cog, ctx, results="3.100\n2.80\n1.50")
        ctx.send.assert_awaited_once_with(PERMISSION_REPLY, ephemeral=True)
        self.match.get_pymongo_collection.assert_not_called()
        self.assertEqual([participant.result for participant in self.match.participants], [[None] * 3] * 2)

        for label, author in (("staff", member(300, STAFF_ROLE)), ("player hosting the side", member(555))):
            with self.subTest(label):
                if label != "staff":
                    self.match.participants[0] = Participant(user_id="555")
                ctx = self.context(ipy.ComponentContext, author, "match_result_store|TOKEN|0")
                await self.cog.result_store_button.callback.func(self.cog, ctx)
                ctx.send.assert_not_awaited()
                ctx.send_modal.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
