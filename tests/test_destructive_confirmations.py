"""Irreversible staff commands ask first: Cancel and an expired prompt change nothing."""
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

import elo_bot.extensions.auditlog as auditlog_module
import elo_bot.extensions.base.extraction as extraction_module
import elo_bot.extensions.base.manage as manage_module
import elo_bot.extensions.data as data_module
import elo_bot.extensions.giveaway as giveaway_module
import elo_bot.extensions.helper as helper_module
import elo_bot.extensions.player as player_module
import elo_bot.extensions.season as season_module
from elo_bot.extensions.auditlog import AuditlogCommands
from elo_bot.extensions.base import BaseCommands
from elo_bot.extensions.data import DataCommands
from elo_bot.extensions.giveaway import GiveawayCommands
from elo_bot.extensions.helper import HelperCommands
from elo_bot.extensions.player import PlayerCommands
from elo_bot.extensions.season import SeasonCommands
from elo_bot.config.emojis import ERROR_EMOJI
from tests._contexts import answer_prompt

BASE_LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A1%3AAAAAA"


class TestDestructiveConfirmations(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(SeasonCommands, "_latest_season_number", new=AsyncMock(return_value=0)))

    def scenarios(self):
        """Each command, how to run it, and the writes that must not happen without Confirm."""
        user = MagicMock(spec=ipy.Member, id=123, mention="<@123>", roles=[], remove_role=AsyncMock())
        base = MagicMock(district="Barbarian Camp", delete=AsyncMock())
        helper = MagicMock(delete=AsyncMock())
        deregister = AsyncMock()
        bot = MagicMock()
        return (
            ("data reset elo", DataCommands(bot).data_reset_elo, {"elo": 1000},
             lambda: patch.object(data_module, "Player"), lambda players: players.find_all.assert_not_called()),
            ("data reset all", DataCommands(bot).data_reset_all, {},
             lambda: patch.object(data_module, "guard_full_reset", new=AsyncMock()),
             lambda guard: guard.assert_not_awaited()),
            ("season reset", SeasonCommands(bot).season_reset, {},
             lambda: patch.object(season_module, "transaction", new=AsyncMock()),
             lambda transaction: transaction.assert_not_awaited()),
            ("auditlog clear", AuditlogCommands(bot).auditlog_clear, {},
             lambda: patch.object(auditlog_module.AuditLogEntry, "delete_all", new=AsyncMock()),
             lambda delete_all: delete_all.assert_not_awaited()),
            ("helper remove", HelperCommands(bot).helper_remove, {"user": user},
             lambda: patch.object(helper_module, "Helper", find_one=AsyncMock(return_value=helper)),
             lambda _helpers: (helper.delete.assert_not_awaited(), user.remove_role.assert_not_awaited())),
            ("player deregister", PlayerCommands(bot).player_deregister, {"player": user},
             lambda: patch.multiple(player_module, guard_deregistration=AsyncMock(), deregister_player=deregister,
                                    Player=MagicMock(find_one=AsyncMock(return_value=MagicMock()))),
             lambda _patched: deregister.assert_not_awaited()),
            ("base remove", BaseCommands(bot).base_remove, {"base_link": BASE_LINK},
             lambda: patch.object(manage_module, "BaseLayout", find_one=AsyncMock(return_value=base)),
             lambda _layouts: base.delete.assert_not_awaited()),
            ("base fingerprint remove all", BaseCommands(bot).base_fingerprint_remove, {},
             lambda: patch.object(extraction_module, "remove_all_fingerprints", new=AsyncMock()),
             lambda remove: remove.assert_not_awaited()),
            ("giveaway end", GiveawayCommands(bot).giveaway_end, {"msg_id": "42"},
             lambda: patch.object(giveaway_module.Giveaway, "get",
                                  new=AsyncMock(return_value=MagicMock(ended=False, draw_id=None))),
             lambda _get: None),
        )

    async def test_cancel_and_expiry_change_nothing(self) -> None:
        for name, command, options, patcher, assert_unchanged in self.scenarios():
            for answer in ("cancel", "timeout"):
                with self.subTest(command=name, answer=answer):
                    ctx = MagicMock(spec=ipy.SlashContext, id=7)
                    click = answer_prompt(ctx, answer)
                    end = AsyncMock()
                    with patcher() as write, patch.object(GiveawayCommands, "end_giveaway", new=end):
                        await command.callback(ctx, **options)

                    self.assertIn("*Note: you cannot undo this action.*", ctx.send.await_args.args[0])
                    assert_unchanged(write)
                    end.assert_not_awaited()
                    if answer == "cancel":
                        closed = click.edit_origin.await_args.kwargs["content"]
                    else:
                        closed = ctx.edit.await_args.kwargs["content"]
                    self.assertTrue(closed.endswith("Nothing changed."), closed)

    async def test_confirm_after_losing_the_role_changes_nothing(self) -> None:
        cog = SeasonCommands(MagicMock())
        ctx = MagicMock(spec=ipy.SlashContext, id=7)
        ctx.command = cog.season_reset
        click = answer_prompt(ctx, "confirm")
        click.guild = MagicMock()
        click.author.has_role.return_value = False
        with patch.object(season_module, "transaction", new=AsyncMock()) as transaction:
            await cog.season_reset.callback(ctx)

        transaction.assert_not_awaited()
        click.defer.assert_not_awaited()
        self.assertEqual(click.edit_origin.await_args.kwargs,
                         {"content": f"{ERROR_EMOJI} You do not have permission to run this command!",
                          "components": []})


if __name__ == "__main__":
    unittest.main()
