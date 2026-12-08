"""`/data edit player`: one write for every chosen field, and nothing written when any check fails."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import coc
from beanie.odm.fields import ExpressionField

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import LVL1_ROLES, LVL2_ROLES
from elo_bot.extensions.data import DataCommands



class TestDataEditPlayer(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.bot = MagicMock(ext={})
        self.bot.coc_client.get_player = AsyncMock(return_value=SimpleNamespace(tag="#NEW", name="Nova Main"))
        self.cog = DataCommands(self.bot)
        self.player = MagicMock(id="123", tag="#OLD", elo=1000, highest_elo=1100, priority=False)
        self.tag_owner = None
        model = self.enterContext(patch("elo_bot.extensions.data.Player"))
        model.user_id, model.tag = ExpressionField("user_id"), ExpressionField("tag")
        model.find_one = AsyncMock(side_effect=lambda query: self.player if "user_id" in query else self.tag_owner)
        self.write = model.get_pymongo_collection.return_value.find_one_and_update = AsyncMock(side_effect=self.stored)
        self.user = MagicMock(id=123)
        self.user.__str__.return_value = "Nova"

    def stored(self, query, update, **_):
        document = {field: getattr(self.player, field) for field in ("tag", "elo", "highest_elo", "priority")}
        document.update(update["$set"])
        for field, value in update.get("$max", {}).items():
            document[field] = max(document[field], value)
        return document

    def written(self) -> dict:
        query, update = self.write.await_args.args
        self.assertEqual(query, {"_id": "123"})
        return update

    def context(self, *roles):
        ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
        ctx.author.has_role.side_effect = lambda role: int(role) in {int(r) for r in roles}
        return ctx

    async def edit(self, ctx=None, **fields):
        ctx = ctx or self.context(LVL1_ROLES[0])
        await self.cog.data_edit_player.callback.func(self.cog, ctx, self.user, **fields)
        return ctx

    async def test_each_field_is_written_once_and_listed_old_to_new(self) -> None:
        ctx = await self.edit(elo=1050, highest_elo=1200, priority=True, player_tag="#new")

        self.bot.coc_client.get_player.assert_awaited_once_with("#new")
        self.write.assert_awaited_once()
        self.assertEqual(self.written(), {"$set": {"tag": "#NEW", "last_known_name": "Nova Main", "elo": 1050, "highest_elo": 1200, "priority": True}})
        ctx.send.assert_awaited_once_with(
            f"{SUCCESS_EMOJI} **Nova**'s player data is now changed.\n"
            "**Tag:** `#OLD` → `#NEW`\n**Elo:** `1000` → `1050`\n**Highest Elo:** `1100` → `1200`\n"
            "**Priority:** `False` → `True`", ephemeral=True)

    async def test_raising_elo_above_the_highest_lifts_it(self) -> None:
        cases = (({"elo": 1300}, {"$set": {"elo": 1300}, "$max": {"highest_elo": 1300}}),
                 ({"elo": 1300, "highest_elo": 1250}, {"$set": {"elo": 1300, "highest_elo": 1300}}))
        for fields, update in cases:
            with self.subTest(fields=fields):
                await self.edit(**fields)
                self.assertEqual(self.written(), update)

    async def test_elo_fields_need_lvl1_but_the_others_only_lvl2(self) -> None:
        staff = self.context(LVL2_ROLES[-1])
        for fields in ({"elo": 900}, {"highest_elo": 900}):
            with self.subTest(fields=fields):
                ctx = await self.edit(self.context(LVL2_ROLES[-1]), **fields, priority=True)
                ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} You do not have permission to run this command!",
                                                  ephemeral=True)
        self.write.assert_not_awaited()

        await self.edit(staff, priority=True)
        self.write.assert_awaited_once()
        self.assertEqual(self.written(), {"$set": {"priority": True}})

    async def test_failed_tag_checks_write_nothing(self) -> None:
        cases = {
            "taken": ("The player tag is already linked to another player.", None),
            "same": ("The player tag is already linked to the chosen user.", "#OLD"),
            "unknown": ("The player tag you have provided is invalid.",
                        coc.errors.NotFound(SimpleNamespace(status=404, reason="Not Found"), {})),
        }
        for name, (reply, setup) in cases.items():
            with self.subTest(name):
                self.tag_owner = MagicMock() if name == "taken" else None
                self.bot.coc_client.get_player = AsyncMock(
                    side_effect=setup if isinstance(setup, Exception) else None,
                    return_value=SimpleNamespace(tag=setup or "#NEW"))
                ctx = await self.edit(elo=1500, player_tag="#X")
                self.write.assert_not_awaited()
                ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} {reply}", ephemeral=True)

    async def test_no_field_or_unregistered_user_writes_nothing(self) -> None:
        ctx = await self.edit()
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} Choose at least one field to change.", ephemeral=True)

        self.write.side_effect = None
        self.write.return_value = None
        ctx = await self.edit(priority=True)
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} The user is no longer registered. Nothing was changed.",
                                          ephemeral=True)

        self.write.reset_mock()
        self.player = None
        ctx = await self.edit(priority=True)
        self.write.assert_not_awaited()
        ctx.send.assert_awaited_once_with(f"{ERROR_EMOJI} The user is not registered in the elo system.",
                                          ephemeral=True)

    def test_user_id_move_keeps_its_own_command(self) -> None:
        self.assertEqual(DataCommands.data_edit_user_id.resolved_name, "data edit user-id")
        self.assertEqual(DataCommands.data_edit_player.resolved_name, "data edit player")


if __name__ == "__main__":
    unittest.main()
