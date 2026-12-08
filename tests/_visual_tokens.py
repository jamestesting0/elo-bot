"""Visual review screens for the token panels: Active Items, the use form, History on the balance and shop review."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import elo_bot.extensions.tokens as tokens_module
import elo_bot.features.tokens.item_view as item_view_module
from elo_bot.config.ids import GUILD_IDS
from elo_bot.core.token_items import TokenItem
from elo_bot.db.token_models import TokenItemUse, TokenLedgerEntry, TokenWallet
from elo_bot.extensions.tokens import TokenCommands
from tests._visual import screen

NOW = 1_796_644_800  # 2026-12-07 12:00 UTC, the catalog's clock
NOVA = "400000000000000001"
KEY = "0" * 32
WALLET = TokenWallet.model_construct(id=NOVA, user_id=NOVA, balance=3200, inventory={
    TokenItem.PRIORITY_PRO: 3, TokenItem.DISTRICT: 2, TokenItem.CHALLENGE: 1})
ACTIVE = [
    TokenItemUse.model_construct(id=f"{NOVA}:use:1", wallet_id=NOVA, item=TokenItem.PRIORITY_PRO, slot="queue",
                                 state="armed", active=True, activation_order=1),
    TokenItemUse.model_construct(id=f"{NOVA}:use:2", wallet_id=NOVA, item=TokenItem.PRIORITY_PRO, slot="queue",
                                 state="queued", active=True, activation_order=2),
    TokenItemUse.model_construct(id=f"{NOVA}:use:3", wallet_id=NOVA, item=TokenItem.DISTRICT, slot="district",
                                 state="armed", active=True, activation_order=3, district="Goblin Mines"),
]
LEDGER = [
    TokenLedgerEntry.model_construct(id="3", wallet_id=NOVA, kind="purchase", amount=-3000, item=TokenItem.PRIORITY_PRO,
                                     item_quantity=3, created_at=NOW - 600, market_id=None),
    TokenLedgerEntry.model_construct(id="2", wallet_id=NOVA, kind="payout", amount=1200, created_at=NOW - 7200,
                                     market_id=None),
    TokenLedgerEntry.model_construct(id="1", wallet_id=NOVA, kind="grant", amount=5000, created_at=NOW - 86400,
                                     market_id=None),
]


def _query(rows: list) -> MagicMock:
    query = MagicMock()
    query.sort.return_value.to_list = AsyncMock(return_value=rows)
    return query


def _ctx(**fields) -> MagicMock:
    ctx = MagicMock(guild_id=GUILD_IDS[0], id=1, defer=AsyncMock(), send=AsyncMock(), send_modal=AsyncMock(),
                    edit=AsyncMock(), edit_origin=AsyncMock(), message=None, **fields)
    ctx.author.id = int(NOVA)
    ctx.author.display_name = "Nova"
    ctx.author.display_avatar.url = "assets/images/elo-bot.png"
    ctx.author.has_role.return_value = False
    return ctx


def _run(callback, ctx, *args, wallets: list[TokenWallet] | None = None) -> None:
    """`wallets` are the reads in order, for a screen whose wallet changes during the callback."""
    cog = TokenCommands(MagicMock())
    wallet = AsyncMock(side_effect=wallets) if wallets else AsyncMock(return_value=WALLET)
    with patch.object(tokens_module, "ensure_wallet", new=wallet), \
            patch.object(tokens_module, "TokenWallet", MagicMock(find_one=AsyncMock(return_value=WALLET))), \
            patch.object(item_view_module.TokenItemUse, "find", return_value=_query(ACTIVE)), \
            patch.object(item_view_module, "uuid4", return_value=MagicMock(hex=KEY)), \
            patch.object(tokens_module.TokenLedgerEntry, "find", return_value=_query(LEDGER)), \
            patch.object(tokens_module, "market_scopes", new=AsyncMock(return_value={})), \
            patch.object(tokens_module, "wallet_summary", new=AsyncMock(return_value=(3200, 0))), \
            patch.object(tokens_module, "betting_stats", new=AsyncMock(return_value={})), \
            patch.object(tokens_module, "open_bet_lines", new=AsyncMock(return_value=[])), \
            patch.object(tokens_module, "bet_options", new=AsyncMock(return_value=[])), \
            patch.object(tokens_module, "member_guild", new=AsyncMock()), \
            patch.object(tokens_module, "fetch_member_otherwise_user", new=AsyncMock(return_value=ctx.author)), \
            patch.object(tokens_module.ParticipantStake, "find", return_value=MagicMock(to_list=AsyncMock(return_value=[]))):
        asyncio.run(callback.callback.func(cog, ctx, *args))


def inventory() -> dict:
    """Your own inventory: the use select, and Active Items beside the page arrows."""
    ctx = _ctx()
    _run(TokenCommands.tokens_inventory, ctx)
    return screen("Tokens inventory with Active Items", "/tokens inventory", call=ctx.send.await_args)


def use_form() -> dict:
    """Picking an item opens its use form: the amount, plus the district for District Choice."""
    ctx = _ctx(custom_id=f"tokenitems|pick|{NOVA}|inventory|0|{KEY}", values=["district_choice"])
    ctx.message = MagicMock(id=1, flags=0, edit=AsyncMock())
    _run(TokenCommands.token_item_control, ctx)
    return screen("Use form, District Choice", "/tokens inventory → Select an item to use",
                  modal=ctx.send_modal.await_args.args[0])


def used() -> dict:
    """After the form, the inventory redraws with what was activated."""
    ctx = _ctx(custom_id=f"tokenuse|queue_priority_pro|{NOVA}|0")
    with patch.object(tokens_module.items, "activate_many", new=AsyncMock(return_value=ACTIVE[:2])):
        after = TokenWallet.model_construct(**{**WALLET.model_dump(), "inventory": {
            **WALLET.inventory, TokenItem.PRIORITY_PRO: 1}})
        _run(TokenCommands.token_use_form, ctx, "2", wallets=[WALLET, after])
    return screen("Inventory after using 2 items", "/tokens inventory → use form → Submit",
                  **ctx.edit.await_args.kwargs)


def active_items() -> dict:
    """Active Items lists activations in order; Back returns to the inventory page."""
    ctx = _ctx(custom_id=f"tokenactive|open|{NOVA}|0|0")
    _run(TokenCommands.token_active_control, ctx)
    return screen("Active Items", "/tokens inventory → Active Items", **ctx.edit_origin.await_args.kwargs)


def balance() -> dict:
    """The balance carries History."""
    ctx = _ctx()
    _run(TokenCommands.tokens_balance, ctx)
    return screen("Tokens balance with History", "/tokens balance", call=ctx.send.await_args)


def history() -> dict:
    """History replaces the balance; Back returns to it."""
    ctx = _ctx(custom_id=f"tokenhistory|{NOVA}|{NOVA}")
    _run(TokenCommands.token_balance_control, ctx)
    return screen("Token history with Back", "/tokens balance → History", **ctx.edit_origin.await_args.kwargs)


def shop_review() -> dict:
    """`/tokens shop item amount` opens the Buy review with the total."""
    ctx = _ctx()
    with patch.object(tokens_module, "uuid4", return_value=MagicMock(hex=KEY)):
        _run(TokenCommands.tokens_shop, ctx, "queue_priority_pro", 3)
    return screen("Shop review for 3 items", "/tokens shop item:Queue Priority Pro amount:3",
                  call=ctx.send.await_args)


SCREENS = {
    "tokens_inventory": inventory,
    "tokens_use_form": use_form,
    "tokens_used": used,
    "tokens_active_items": active_items,
    "tokens_balance": balance,
    "tokens_history": history,
    "tokens_shop_review": shop_review,
}
