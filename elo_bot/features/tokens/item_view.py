from uuid import uuid4
from collections import Counter
from time import time

import interactions as ipy

from elo_bot.config.game import DISTRICT_INDEX
from elo_bot.discord.modals import ModalSelectLabel
from elo_bot.config.emojis import ERROR_EMOJI, REFRESH_EMOJI, SUCCESS_EMOJI, TOKEN_EMOJI, TOKEN_ITEM_EMOJIS
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import add_line_fields, embed_color, footer_image
from elo_bot.core.token_items import ITEMS, TokenItem
from elo_bot.db.token_models import TokenItemUse, TokenWallet
from elo_bot.features.tokens.items import ITEM_SLOTS

PAGE_SIZE = 3
# A code line is 19 characters, so a page of codes fills one 1,024-character field.
CODES_PER_PAGE = 50
PAGES = -(-len(ITEMS) // PAGE_SIZE)


def format_item_price(price: int) -> str:
    return f"{price:,} {TOKEN_EMOJI}"


def purchase_line(price: int, amount: int) -> str:
    """The Buy review's price line; the Buy button compares it whole, so a changed price or amount is caught."""
    if amount == 1:
        return format_item_price(price)
    return f"{format_item_price(price)} × `{amount:,}` = {format_item_price(price * amount)}"


def purchase_review(owner: str, page: int, key: str, item: TokenItem,
                    amount: int = 1) -> tuple[ipy.Embed, list[ipy.Button]]:
    listing = ITEMS[item]
    embed = ipy.Embed(title=f"**{listing.name}**", description=purchase_line(listing.price, amount),
                      color=embed_color(), footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()))
    amount_suffix = f"|{amount}" if amount != 1 else ""
    return embed, [
        ipy.Button(style=ipy.ButtonStyle.SUCCESS, label="Buy",
                   custom_id=f"tokenitems|buy|{owner}|shop|{page}|{key}|{item}{amount_suffix}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Back",
                   custom_id=f"tokenitems|back|{owner}|shop|{page}|{key}"),
    ]


def use_form(item: TokenItem, owned: int, owner: str, page: int) -> ipy.Modal:
    """The form a pick in your own inventory opens: how many to use, and the district for District Choice."""
    fields = [ipy.ShortText(label="Amount", custom_id="amount", value="1", placeholder=f"Owned: {owned:,}",
                            required=True, max_length=3)]
    if item is TokenItem.DISTRICT:
        fields.append(ModalSelectLabel(label="District", component=ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=name, value=name) for name in DISTRICT_INDEX),
            custom_id="district", placeholder="Select a district")))
    return ipy.Modal(*fields, title=f"Use {ITEMS[item].name}", custom_id=f"tokenuse|{item.value}|{owner}|{page}")


def _live_codes(uses: list[TokenItemUse]) -> list[tuple[str, int]]:
    now = int(time())
    return [(use.target, use.expires_at) for use in uses if use.item is TokenItem.CHALLENGE and use.state == "armed"
            and use.target and use.expires_at is not None and use.expires_at > now]


async def live_challenge_codes(wallet: TokenWallet) -> list[tuple[str, int]]:
    """The wallet's issued Challenge Override codes that can still be redeemed, oldest first."""
    return _live_codes(await TokenItemUse.find(
        {"wallet_id": wallet.id, "slot": ITEM_SLOTS[TokenItem.CHALLENGE], "state": "armed",
         "expires_at": {"$gt": int(time())}}).sort([("activation_order", 1), ("_id", 1)]).to_list())


def challenge_code_receipt(uses: list[TokenItemUse]) -> str:
    codes = _live_codes(uses)
    if not codes:
        return f"{ERROR_EMOJI} This use has no valid Challenge Override codes left."
    first_code, expires_at = codes[0]
    expiry = ipy.Timestamp.fromtimestamp(expires_at).format(ipy.TimestampStyles.RelativeTime)
    if len(codes) == 1:
        return (f"{SUCCESS_EMOJI} Save `{first_code}` for the `override_code` option in `/challenge send`. "
                f"It expires {expiry}.")
    code_lines = "\n".join(code for code, _ in codes)
    return (f"{SUCCESS_EMOJI} Save these codes for the `override_code` option in `/challenge send`.\n"
            f"They expire {expiry}.\n```\n{code_lines}\n```")


def activation_details(uses: list[TokenItemUse], *, hidden: bool) -> str:
    counts = Counter("Queued" if use.state == "queued" else "Pending" if use.item is TokenItem.EXP
                     else "Ready" if use.state == "armed" else "Reserved" for use in uses)
    details = " · ".join(f"{status}: `{count:,}`" if count > 1 else status for status, count in counts.items())
    code = next((use.target for use in uses if use.item is TokenItem.CHALLENGE and use.state == "armed"), None)
    if hidden and code:
        details += f" · `{code}`"
    return details


async def active_item_panel(wallet: TokenWallet, *, hidden: bool = False, page: int = 0,
                            inventory_page: int | None = None) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    """`inventory_page` is the inventory page the panel was opened from; Back returns there."""
    uses = await TokenItemUse.find({"wallet_id": wallet.id, "active": True}).sort(
        [("activation_order", 1), ("_id", 1)]).to_list()
    embed = ipy.Embed(title="**Active Items**", color=embed_color())
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    groups = {}
    positions = Counter()
    available = []
    for use in uses:
        groups.setdefault((use.item, use.district), []).append(use)
        positions[use.slot] += 1
        if use.state == "queued" or use.state == "armed" and use.item is not TokenItem.EXP:
            available.append((use, positions[use.slot]))
    for (item, district), activations in groups.items():
        listing = ITEMS[item]
        emoji = TOKEN_ITEM_EMOJIS.get(item)
        name = listing.name + (f" · {district}" if district else "")
        embed.add_field(name=(f"{emoji} " if emoji else "") + f"**{name}**",
                        value=activation_details(activations, hidden=hidden))
    # Issued codes are not active items, but each stays readable here until it expires or is redeemed, so a
    # code whose private receipt was lost can still be used. Only a hidden panel shows them.
    # The panel's pager pages the codes too, so any number of them stays within Discord's embed limits.
    codes = await live_challenge_codes(wallet)
    pages = max(1, -(-len(available) // 25), -(-len(codes) // CODES_PER_PAGE) if hidden else 1)
    page = min(page, pages - 1)
    if codes and not hidden:
        embed.add_field(name="**Challenge Override Codes**",
                        value=f"Ready: `{len(codes):,}` · Open a hidden `/tokens inventory` to see them.")
    elif shown := codes[page * CODES_PER_PAGE:(page + 1) * CODES_PER_PAGE]:
        first = page * CODES_PER_PAGE + 1
        heading = ("**Challenge Override Codes**" if len(codes) <= CODES_PER_PAGE
                   else f"**Challenge Override Codes** · {first:,}–{first + len(shown) - 1:,} of {len(codes):,}")
        add_line_fields(embed, heading, [f"`{code}`" for code, _ in shown])
    options = [ipy.StringSelectOption(
        label=f"{ITEMS[use.item].name} · #{position}", value=use.id, emoji=TOKEN_ITEM_EMOJIS.get(use.item),
        description=("Queued" if use.state == "queued" else "Ready") + (f" · {use.district}" if use.district else ""))
        for use, position in available[page * 25:(page + 1) * 25]]
    controls = []
    if not uses and not codes:
        embed.description = "You have no active items."
    elif not uses:
        embed.description = "Use these codes in the `override_code` option of `/challenge send`."
    elif options:
        embed.description = "Items are used in activation order. Select an unused activation to return it to inventory."
    else:
        embed.description = "Reserved and pending items cannot be disabled."
    origin = f"|{inventory_page}" if inventory_page is not None else ""
    if options:
        controls.append(ipy.ActionRow(ipy.StringSelectMenu(
            *options, custom_id=f"tokenactive|disable|{wallet.user_id}|{page}{origin}",
            placeholder="Select one activation to disable")))
    buttons = [ipy.Button(style=ipy.ButtonStyle.SECONDARY, emoji=REFRESH_EMOJI,
                           custom_id=f"tokenactive|refresh|{wallet.user_id}|{page}{origin}")]
    if pages > 1:
        buttons.extend([
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 0,
                       custom_id=f"tokenactive|page|{wallet.user_id}|{max(0, page - 1)}{origin}"),
            ipy.Button(style=ipy.ButtonStyle.SECONDARY, label=f"{page + 1}/{pages}", disabled=True,
                       custom_id=f"tokenactive|page|{wallet.user_id}|{page}{origin}"),
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page == pages - 1,
                       custom_id=f"tokenactive|page|{wallet.user_id}|{page + 1}{origin}"),
        ])
    if inventory_page is not None:
        buttons.append(ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Back",
                                  custom_id=f"tokenactive|back|{wallet.user_id}|{page}{origin}"))
    controls.append(ipy.ActionRow(*buttons))
    return embed, controls


async def item_panel(wallet: TokenWallet, mode: str, page: int, *,
                     hidden: bool = False, viewer_id: str | None = None) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    viewer_id = viewer_id or wallet.user_id
    read_only = viewer_id != wallet.user_id
    shop = mode == "shop"
    title = "Token Shop" if shop else "Tokens Inventory"
    embed = ipy.Embed(title=f"**{title}**", color=embed_color())
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    active = {}
    if not shop:
        for use in await TokenItemUse.find({"wallet_id": wallet.id, "active": True}).sort(
                [("activation_order", 1), ("_id", 1)]).to_list():
            active.setdefault(use.item, []).append(use)
    if not shop and not active and not any(wallet.inventory.values()):
        embed.description = "No items." if read_only else "Your inventory is empty. Use `/tokens shop`."
        # With only issued codes left, the owner keeps the Active Items button that shows them.
        if read_only or not await live_challenge_codes(wallet):
            return embed, []
    visible = [item for item in ITEMS if shop or wallet.inventory.get(item, 0) > 0 or item in active]
    pages = max(1, -(-len(visible) // PAGE_SIZE))
    page = min(page, pages - 1)
    selected = visible[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    options = []
    if shop:
        embed.description = f"**Available:** {max(wallet.balance, 0):,} {TOKEN_EMOJI}"
    for item in selected:
        listing = ITEMS[item]
        emoji = TOKEN_ITEM_EMOJIS.get(item)
        name = (f"{emoji} " if emoji else "") + f"**{listing.name}**"
        quantity = wallet.inventory.get(item, 0)
        details = format_item_price(listing.price) if shop else f"Owned: `{quantity:,}`"
        if item in active:
            details += f" · {activation_details(active[item], hidden=hidden and not read_only)}"
        embed.add_field(name=name, value=f"{details}\n{listing.description}")
        if not read_only and (shop or (quantity and listing.activatable)):
            options.append(ipy.StringSelectOption(label=listing.name, value=item.value, emoji=emoji))
    action = uuid4().hex
    target_suffix = f"|{wallet.user_id}" if read_only else ""
    rows = []
    if options:
        rows.append(ipy.ActionRow(ipy.StringSelectMenu(
            *options, custom_id=f"tokenitems|pick|{viewer_id}|{mode}|{page}|{action}",
            placeholder="Select an item to buy" if shop else "Select an item to use",
        )))
    pager = [
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 0,
                   custom_id=f"tokenitems|page|{viewer_id}|{mode}|{page - 1}|{action}{target_suffix}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY, label=f"{page + 1}/{pages}", disabled=True,
                   custom_id=f"tokenitems|page|{viewer_id}|{mode}|{page}|{action}{target_suffix}"),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page + 1 == pages,
                   custom_id=f"tokenitems|page|{viewer_id}|{mode}|{page + 1}|{action}{target_suffix}"),
    ]
    if not shop and not read_only:
        pager.append(ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Active Items",
                                custom_id=f"tokenactive|open|{viewer_id}|0|{page}"))
    rows.append(ipy.ActionRow(*pager))
    return embed, rows
