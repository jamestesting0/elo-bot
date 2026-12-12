import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy
from beanie.odm.settings.document import DocumentSettings

import elo_bot.extensions.season as commands
from elo_bot.db import Player, Season
from tests._contexts import confirm_prompts, prompt_outcome


def apply_set(row, update):
    for path, value in update.get("$set", {}).items():
        target = row
        parts = path.split(".")
        for key in parts[:-1]:
            target = target.setdefault(key, {})
        target[parts[-1]] = deepcopy(value)


class TestSeasonStateConsistency(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for model in (Season, Player):
            self.enterContext(patch.object(model, "_document_settings", DocumentSettings(
                name=model.__name__, use_state_management=True,
            )))
        self.bot = MagicMock(ext={}, get_ext=MagicMock(return_value=None))
        self.cog = commands.SeasonCommands(self.bot)

    async def test_reset_preserves_concurrent_presets_and_original_season_snapshot(self) -> None:
        for original_elo, expected_elo in ((1400, 1340), (900, 950)):
            with self.subTest(original_elo=original_elo):
                seed = Player.model_construct(
                    id="100", user_id="100", tag="#P", elo=original_elo, highest_elo=1400,
                )
                seed._save_state()
                row = deepcopy(seed.get_saved_state())
                row["district_presets"] = ["Barbarian Camp", None, None]
                row["blocked_users"] = ["200"]
                updates = []

                async def write(_query, update, **_kwargs):
                    updates.append(deepcopy(update))
                    apply_set(row, update)
                    return deepcopy(row)

                collection = MagicMock(find_one_and_update=AsyncMock(side_effect=write))
                players = MagicMock(to_list=AsyncMock(return_value=[seed]))
                seasons = MagicMock()
                seasons.sort.return_value.first_or_none = AsyncMock(return_value=None)
                ctx = MagicMock(spec=ipy.SlashContext, id=123, defer=AsyncMock(), send=AsyncMock())
                used = confirm_prompts(self, commands)
                inserted = []

                async def insert_season(document, **_kwargs):
                    inserted.append(document)
                    return document

                async def transaction(action):
                    return await action(object())

                with (
                    patch.object(commands, "transaction", new=transaction),
                    patch.object(Season, "get", new=AsyncMock(return_value=None)),
                    patch.object(Player, "find_all", return_value=players),
                    patch.object(Player, "get_pymongo_collection", return_value=collection),
                    patch.object(Season, "find_all", return_value=seasons),
                    patch.object(Season, "insert", new=insert_season),
                ):
                    await self.cog.season_reset.callback.func(self.cog, ctx, start_date="1", end_date="2")

                self.assertEqual(row["district_presets"], ["Barbarian Camp", None, None])
                self.assertEqual(row["blocked_users"], ["200"])
                self.assertEqual(row["elo"], expected_elo)
                self.assertEqual(updates, [{"$set": {"elo": expected_elo}}])
                self.assertEqual(len(inserted), 1)
                self.assertEqual(inserted[0].players[0].elo, original_elo)
                self.assertIn("season 1 is recorded", prompt_outcome(used))
