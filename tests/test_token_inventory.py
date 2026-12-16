import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from elo_bot.core.finals import FinalError
from elo_bot.core.token_items import TokenItem
from elo_bot.db.token_models import TokenItemUse, TokenWallet
from elo_bot.extensions.tokens import ITEM_CONTROL
from elo_bot.features.tokens.item_view import PAGES, item_panel
from elo_bot.features.tokens.items import activate_many


class TestTokenInventory(unittest.IsolatedAsyncioTestCase):
    async def test_inventory_filters_unowned_inactive_items_and_repaginates_after_items_disappear(self):
        wallet = TokenWallet.model_construct(id="1", user_id="1", inventory={
            TokenItem.PRIORITY_PRO: 0, TokenItem.PRIORITY_ULTRA: 2, TokenItem.DISTRICT: 0,
            TokenItem.CHALLENGE: 0, TokenItem.PROTECTION: 0, TokenItem.EXP: 4,
        })
        uses = [
            TokenItemUse.model_construct(id="district-head", wallet_id="1", item=TokenItem.DISTRICT,
                                         slot="district", state="reserved"),
            TokenItemUse.model_construct(id="district-next", wallet_id="1", item=TokenItem.DISTRICT,
                                         slot="district", state="queued"),
            TokenItemUse.model_construct(id="protection", wallet_id="1", item=TokenItem.PROTECTION,
                                         slot="protection", state="armed"),
        ]
        query = MagicMock(to_list=AsyncMock(return_value=uses))
        query.sort.return_value = query
        with patch("elo_bot.features.tokens.item_view.TokenItemUse.find", return_value=query):
            first, controls = await item_panel(wallet, "inventory", 0)
            second, _ = await item_panel(wallet, "inventory", 1)
            self.assertEqual([field.name for field in first.fields],
                             ["**Queue Priority Ultra**", "**District Choice**", "**Rank Protection**"])
            self.assertEqual([field.name for field in second.fields], ["**EXP Potion**"])
            self.assertEqual(controls[-1].components[1].label, "1/2")
            self.assertFalse(controls[-1].components[2].disabled)
            self.assertEqual((controls[-1].components[3].label, controls[-1].components[3].custom_id),
                             ("Active Items", "tokenactive|open|1|0|0"))

            query.to_list.return_value = []
            wallet.inventory[TokenItem.PRIORITY_ULTRA] = 0
            remaining, controls = await item_panel(wallet, "inventory", 1)
            self.assertEqual([field.name for field in remaining.fields], ["**EXP Potion**"])
            self.assertEqual(controls[-1].components[1].label, "1/1")
            self.assertTrue(controls[-1].components[0].disabled)
            self.assertTrue(controls[-1].components[2].disabled)
            self.assertEqual(controls[-1].components[3].custom_id, "tokenactive|open|1|0|0")

            shop, _ = await item_panel(wallet, "shop", 0)
            self.assertTrue(any("Queue Priority Pro" in field.name for field in shop.fields))
            wallet.inventory[TokenItem.EXP] = 0
            empty, controls = await item_panel(wallet, "inventory", 0)
            self.assertEqual(empty.fields, [])
            self.assertEqual(controls, [])

    async def test_retry_card_is_buyable_in_shop_but_not_activatable_from_inventory(self):
        wallet = TokenWallet.model_construct(id="1", user_id="1", balance=2000, inventory={TokenItem.RETRY: 2})
        query = MagicMock(to_list=AsyncMock(return_value=[]))
        query.sort.return_value = query
        with patch("elo_bot.features.tokens.item_view.TokenItemUse.find", return_value=query):
            shop_first, shop_controls = await item_panel(wallet, "shop", 0)
            self.assertTrue(any("Retry Card" in field.name for field in shop_first.fields))
            shop_values = [option.value for option in shop_controls[0].components[0].options]
            self.assertIn(TokenItem.RETRY.value, shop_values)
            self.assertIsNotNone(ITEM_CONTROL.match(f"tokenitems|page|1|shop|{PAGES - 1}|{'0' * 32}"))

            inv, inv_controls = await item_panel(wallet, "inventory", 0)
            self.assertEqual([field.name for field in inv.fields], ["**Retry Card**"])
            # Only the pager + Active Items row appears — no "Select an item to use" select menu.
            self.assertEqual(len(inv_controls), 1)
        with self.assertRaises(FinalError):
            await activate_many(wallet, TokenItem.RETRY, "use:1")
