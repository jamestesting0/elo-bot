import asyncio
import logging
import math
import re
from functools import partial
from uuid import uuid4

import interactions as ipy
from interactions.models.discord.message import process_message_payload

from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import add_line_fields, embed_color, footer_image, profile_author
from elo_bot.config.ids import ELO_BLACKLIST_ROLE, GUILD_IDS, LVL1_ROLES
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, LOADING_EMOJI, SUCCESS_EMOJI, TOKEN_EMOJI
from elo_bot.discord.interactions import reply_privately
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.discord.panel_tokens import (
    claim_redraw, is_latest_redraw, panel_edit_lock, panel_token, remember_panel_token, remember_updated_panel,
)
from elo_bot.discord.pagination import (
    InvalidPageError, build_page_button, build_page_jump_modal, clamp_page, parse_page_number,
)
from elo_bot.core.finals import FinalError
from elo_bot.core.token_items import ITEMS, TokenItem
from elo_bot.config.game import DISTRICT_INDEX
from elo_bot.features.tokens import items
from elo_bot.features.tokens.exp import recover_exp, redeem_exp
from elo_bot.features.tokens.item_view import (
    PAGES, active_item_panel, challenge_code_receipt, item_panel, purchase_line, purchase_review, use_form,
)
from elo_bot.features.tokens.item_management import ItemAdjustment, adjust_items, deactivate_item
from elo_bot.features.tokens.awards import recover_awards
from elo_bot.features.tokens.stake_publication import recover_stakes
from elo_bot.features.tokens.queue_items import release_orphan_queue_items
from elo_bot.features.tokens.stats import betting_lines, betting_stats
from elo_bot.features.tokens.wallets import adjust_balance, ensure_wallet, wallet_summary
from elo_bot.db.token_models import ParticipantStake, TokenLedgerEntry, TokenWallet
from elo_bot.discord.decorators import ignore_repeated_clicks
from elo_bot.discord.members import fetch_member_otherwise_user, member_guild
from elo_bot.discord.mentions import member_names
from elo_bot.features.tokens.history import ledger_label, market_scopes, open_bet_lines
from elo_bot.features.tokens.round_betting import bet_options

ITEM_CONTROL = re.compile(
    r"^tokenitems\|(page|pick|buy|district|back)\|\d+\|(shop|inventory)\|\d+\|[a-f0-9]{32}(\|(?:[a-z_]+|\d+))?(\|\d+)?$"
)
OTHER_PLAYERS_VIEW = f"{ERROR_EMOJI} This view belongs to another player."
_RECOVERING_TOKENS = asyncio.Lock()


class TokenCommands(ipy.Extension):
    tokens = ipy.SlashCommand(name="tokens", description="Your token wallet", scopes=GUILD_IDS)

    @ipy.Task.create(ipy.IntervalTrigger(minutes=1))
    async def recover_token_work(self):
        if _RECOVERING_TOKENS.locked():
            return
        async with _RECOVERING_TOKENS:
            for name, step in (
                ("awards", recover_awards),
                ("stakes", partial(recover_stakes, self.bot)),
                ("expired codes", items.release_expired_codes),
                ("orphan queue items", release_orphan_queue_items),
                ("EXP", recover_exp),
            ):
                try:
                    await step()
                except Exception:
                    logging.exception("Token recovery failed: %s", name)

    @ipy.listen(ipy.events.Startup)
    async def start_token_recovery(self):
        self.recover_token_work.start()

    async def _wallet(self, ctx: ipy.InteractionContext, *, user_id: str | None = None) -> TokenWallet:
        if ctx.guild_id not in GUILD_IDS or ctx.author.has_role(ELO_BLACKLIST_ROLE):
            raise FinalError("Use token commands in the Final's server while eligible.")
        owner = str(ctx.author.id)
        if user_id is None or user_id == owner:
            return await ensure_wallet(owner)
        wallet = await TokenWallet.find_one({"user_id": user_id})
        if wallet is None:
            raise FinalError("This player has no token wallet.")
        return wallet

    async def _wallet_user(self, ctx: ipy.InteractionContext, wallet: TokenWallet) -> ipy.User | ipy.Member | None:
        if wallet.user_id == str(ctx.author.id):
            return ctx.author
        return await fetch_member_otherwise_user(await member_guild(ctx), ctx.client, wallet.user_id)

    async def _item_view(self, ctx: ipy.InteractionContext, wallet: TokenWallet, mode: str, page: int,
                         *, hidden: bool, user: ipy.User | ipy.Member | None = None) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
        embed, controls = await item_panel(wallet, mode, page, hidden=hidden, viewer_id=str(ctx.author.id))
        if mode == "inventory":
            embed.author = profile_author(user or await self._wallet_user(ctx, wallet))
        return embed, controls

    async def _items(self, ctx: ipy.SlashContext, mode: str, *, hidden: bool,
                     user: ipy.User | ipy.Member | None = None) -> None:
        await ctx.defer(ephemeral=hidden)
        try:
            wallet = await self._wallet(ctx, user_id=str(user.id) if user is not None else None)
            embed, controls = await self._item_view(ctx, wallet, mode, 0, hidden=hidden, user=user)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        message = await ctx.send(embed=embed, components=controls, ephemeral=hidden)
        if hidden and mode == "inventory":
            remember_panel_token(message.id, ctx.token)

    @tokens.subcommand(sub_cmd_name="shop", sub_cmd_description="Browse items, or review one to buy")
    @ipy.slash_option(name="item", description="Review this item to buy", opt_type=ipy.OptionType.STRING,
                      choices=[ipy.SlashCommandChoice(name=listing.name, value=item.value) for item, listing in ITEMS.items()])
    @ipy.slash_option(name="amount", description="Number of items to buy", opt_type=ipy.OptionType.INTEGER,
                      min_value=1, max_value=1_000_000)
    @ipy.slash_option(name="hidden", description="Make the bot response hidden or not", opt_type=ipy.OptionType.BOOLEAN)
    async def tokens_shop(self, ctx: ipy.SlashContext, item: str | None = None, amount: int = 1,
                          hidden: bool = False) -> None:
        if item is None:
            await self._items(ctx, "shop", hidden=hidden)
            return
        await ctx.defer(ephemeral=hidden)
        try:
            await self._wallet(ctx)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        # Purchases always confirm: the item opens the shop's own Buy review.
        embed, buttons = purchase_review(str(ctx.author.id), 0, uuid4().hex, TokenItem(item), amount)
        await ctx.send(embed=embed, components=buttons, ephemeral=hidden)

    @tokens.subcommand(sub_cmd_name="inventory", sub_cmd_description="View a player's items or use your own")
    @ipy.slash_option(name="user", description="Player whose token inventory to show", opt_type=ipy.OptionType.USER)
    @ipy.slash_option(name="hidden", description="Make the bot response hidden or not", opt_type=ipy.OptionType.BOOLEAN)
    async def tokens_inventory(self, ctx: ipy.SlashContext, hidden: bool = False,
                               user: ipy.User | ipy.Member | None = None) -> None:
        await self._items(ctx, "inventory", hidden=hidden, user=user)

    @ipy.component_callback(re.compile(r"^tokenactive\|(open|disable|refresh|page|back)\|\d+(\|\d+){0,2}$"))
    async def token_active_control(self, ctx: ipy.ComponentContext) -> None:
        _, action, owner, *raw_pages = ctx.custom_id.split("|")
        page = int(raw_pages[0]) if raw_pages else 0
        # Panels opened from an inventory carry its page so Back returns there; older panels have none.
        inventory_page = int(raw_pages[1]) if len(raw_pages) > 1 else None
        if owner != str(ctx.author.id):
            await ctx.send(OTHER_PLAYERS_VIEW, ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        remember_updated_panel(ctx)
        try:
            wallet = await self._wallet(ctx)
            hidden = ctx.message is not None and bool(ctx.message.flags & ipy.MessageFlags.EPHEMERAL)
            if action == "back":
                embed, controls = await self._item_view(ctx, wallet, "inventory", inventory_page or 0,
                                                        hidden=hidden, user=ctx.author)
                await ctx.edit_origin(content="", embed=embed, components=controls)
                return
            content = ""
            if action == "disable":
                try:
                    item = await deactivate_item(wallet, ctx.values[0])
                    content = f"{SUCCESS_EMOJI} Disabled {ITEMS[item].name}. Returned to inventory."
                except FinalError as error:
                    content = f"{ERROR_EMOJI} {error}"
            embed, controls = await active_item_panel(wallet, hidden=hidden, page=page, inventory_page=inventory_page)
            embed.author = profile_author(ctx.author)
            await ctx.edit_origin(content=content, embed=embed, components=controls)
        except FinalError as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")

    @ipy.component_callback(ITEM_CONTROL)
    async def token_item_control(self, ctx: ipy.ComponentContext) -> None:
        _, action, owner, mode, raw_page, key, *values = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(OTHER_PLAYERS_VIEW, ephemeral=True)
            return
        if action == "pick" and mode == "inventory":
            await self._open_use_form(ctx, int(raw_page))
            return
        await ctx.defer(edit_origin=True)
        remember_updated_panel(ctx)
        try:
            message = ctx.message
            hidden = message is not None and bool(message.flags & ipy.MessageFlags.EPHEMERAL)
            page = int(raw_page)
            if not 0 <= page < PAGES:
                raise FinalError("This page is unavailable.")
            if action == "page":
                wallet = await self._wallet(ctx, user_id=values[0] if values else None)
                embed, controls = await self._item_view(ctx, wallet, mode, page, hidden=hidden)
                await ctx.edit_origin(content="", embed=embed, components=controls)
                return
            if action == "district":
                # Inventories drawn before the use form still offer this select; their item is chosen in the form now.
                raise FinalError("This view is outdated. Select the item again.")
            wallet = await self._wallet(ctx)
            content = ""
            if action == "pick":
                embed, buttons = purchase_review(owner, page, key, TokenItem(ctx.values[0]))
                await ctx.edit_origin(content="", embed=embed, components=buttons)
                return
            if action == "buy":
                item = TokenItem(values[0])
                amount = int(values[1]) if len(values) > 1 else 1
                listing = ITEMS[item]
                if not message or not message.embeds or message.embeds[0].description != purchase_line(listing.price, amount):
                    content = f"{ERROR_EMOJI} Price changed. Select the item again to review the current price."
                else:
                    await items.purchase(wallet, item, key, amount=amount)
                    content = (f"{SUCCESS_EMOJI} Purchased {listing.name}." if amount == 1 else
                               f"{SUCCESS_EMOJI} Purchased `{amount:,}` × {listing.name} "
                               f"for {listing.price * amount:,} {TOKEN_EMOJI}.")
            embed, controls = await self._item_view(ctx, await self._wallet(ctx), mode, page, hidden=hidden)
            await ctx.edit_origin(content=content, embed=embed, components=controls)
        except FinalError as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")

    async def _open_use_form(self, ctx: ipy.ComponentContext, page: int) -> None:
        """Open the item's use form, then reset the select so a dismissed form leaves the item pickable."""
        # Claimed before any wait: a form submitted meanwhile claims later and its redraw wins.
        claim = claim_redraw(ctx.message.id)
        item = TokenItem(ctx.values[0])
        if not ITEMS[item].activatable:
            await ctx.send(f"{ERROR_EMOJI} {ITEMS[item].name} cannot be activated from inventory. "
                           "Use `/match retry` in a match thread.", ephemeral=True)
            return
        hidden = ctx.message is not None and bool(ctx.message.flags & ipy.MessageFlags.EPHEMERAL)
        token = panel_token(ctx.message.id) if hidden else None
        if hidden and token is None:
            # Once a form opens, only a stored token can redraw a hidden panel, and none is live (older than its
            # 15 minutes, or a restart). Refresh instead: this answer stores one, so the next pick opens the form.
            # Acknowledged before any query, within Discord's 3 seconds.
            await ctx.defer(edit_origin=True)
            remember_updated_panel(ctx)
            try:
                wallet = await self._wallet(ctx)
            except FinalError as error:
                await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
                return
            embed, controls = await self._item_view(ctx, wallet, "inventory", page, hidden=hidden, user=ctx.author)
            await ctx.edit_origin(content=f"{IMPORTANT_EMOJI} This panel was refreshed. Pick the item again to use it.",
                                  embed=embed, components=controls)
            return
        # Only the owned count is read before the form answers the pick; the redraw is drawn after it.
        try:
            wallet = await self._wallet(ctx)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        await ctx.send_modal(use_form(item, wallet.inventory.get(item, 0), str(ctx.author.id), page))
        embed, controls = await self._item_view(ctx, wallet, "inventory", page, hidden=hidden, user=ctx.author)
        # Discord sends nothing when the option a dismissed form left selected is picked again, so the panel is
        # redrawn now, never with this select's own token, which answered with the form.
        async with panel_edit_lock(ctx.message.id):
            if not is_latest_redraw(ctx.message.id, claim):
                return
            try:
                if token is None:
                    # A public panel is the bot's own message, which the bot token can always edit.
                    await edit_channel_message(ctx.message, content="", embed=embed, components=controls)
                else:
                    payload = process_message_payload(content="", embeds=[embed], components=controls)
                    await ctx.client.http.edit_interaction_message(payload, ctx.client.app.id, token, "@original")
            except ipy.errors.HTTPException as error:
                logging.warning("Token inventory redraw after the use form failed: %s", type(error).__name__)

    @ipy.modal_callback(re.compile(r"^tokenuse\|[a-z_]+\|\d+\|\d+$"))
    async def token_use_form(self, ctx: ipy.ModalContext, amount: str, district: list[str] | str | None = None):
        _, raw_item, owner, raw_page = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(OTHER_PLAYERS_VIEW, ephemeral=True)
            return
        # A form opened from a component answers by updating that component's message, as the redraw below does.
        await ctx.defer(edit_origin=True)
        remember_updated_panel(ctx)
        if ctx.message is not None:
            claim_redraw(ctx.message.id)
        item, page = TokenItem(raw_item), int(raw_page)
        listing = ITEMS[item]
        if isinstance(district, list):
            district = district[0] if district else None
        try:
            if not listing.activatable:
                raise FinalError(f"{listing.name} cannot be activated from inventory. "
                                 "Use `/match retry` in a match thread.")
            wallet = await self._wallet(ctx)
            owned = wallet.inventory.get(item, 0)
            if not amount.strip().isdecimal() or not 1 <= int(amount) <= 100:
                raise FinalError("Enter an amount from 1 to 100. Nothing was used.")
            count = int(amount)
            if count > owned:
                raise FinalError(f"You own `{owned:,}` × {listing.name}. Nothing was used.")
            if item is TokenItem.DISTRICT and district not in DISTRICT_INDEX:
                raise FinalError("Select a district for District Choice. Nothing was used.")
        except FinalError as error:
            # Refused before anything was used; the redraw only resets the select.
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            content = ""
        else:
            content = await self._use_items(ctx, wallet, item, count, district)
        hidden = ctx.message is not None and bool(ctx.message.flags & ipy.MessageFlags.EPHEMERAL)
        embed, controls = await self._item_view(ctx, await self._wallet(ctx), "inventory", page, hidden=hidden,
                                                user=ctx.author)
        await self._edit_submitted_panel(ctx, content=content, embed=embed, components=controls)

    @staticmethod
    async def _edit_submitted_panel(ctx: ipy.ModalContext, **kwargs) -> None:
        """Edit the panel the form was opened from, after any older redraw of it still in flight."""
        if ctx.message is None:
            await ctx.edit(ctx.message, **kwargs)
            return
        async with panel_edit_lock(ctx.message.id):
            await ctx.edit(ctx.message, **kwargs)

    async def _use_items(self, ctx: ipy.ModalContext, wallet: TokenWallet, item: TokenItem, count: int,
                         district: str | None) -> str:
        """Use `count` items as the form asked and return the inventory's status line, failures included."""
        listing = ITEMS[item]
        try:
            if item is TokenItem.EXP and count == 1:
                # One potion keeps the panel's immediate grant, with its pending state.
                await self._edit_submitted_panel(ctx, content=f"{LOADING_EMOJI} Granting 3,000 server EXP...",
                                                 components=[])
                use = await redeem_exp(wallet, f"use:{ctx.id}")
                return (f"{SUCCESS_EMOJI} EXP Potion queued." if use.state == "queued"
                        else f"{SUCCESS_EMOJI} Granted 3,000 server EXP.")
            uses = await items.activate_many(wallet, item, f"use:{ctx.id}", amount=count,
                                             district=district if item is TokenItem.DISTRICT else None)
        except FinalError as error:
            return f"{ERROR_EMOJI} {error}"
        verb = "Queued" if item is TokenItem.EXP else "Activated"
        status = f"{SUCCESS_EMOJI} {verb} `{count:,}` × {listing.name}. Items will be used in order."
        if item is TokenItem.CHALLENGE:
            try:
                await reply_privately(ctx, challenge_code_receipt(uses))
            except ipy.errors.HTTPException as error:
                # The codes are already issued; say where they can still be read.
                logging.warning("Challenge Override code receipt failed: %s", type(error).__name__)
                status += (f"\n{IMPORTANT_EMOJI} Your codes could not be sent. "
                           "Open **Active Items** in a hidden `/tokens inventory` to see them.")
        return status

    @tokens.subcommand(sub_cmd_name="balance", sub_cmd_description="Show Available Tokens, stakes, and debt")
    @ipy.slash_option(name="user", description="Player whose token balance to show", opt_type=ipy.OptionType.USER)
    @ipy.slash_option(name="hidden", description="Make the bot response hidden or not", opt_type=ipy.OptionType.BOOLEAN)
    async def tokens_balance(self, ctx: ipy.SlashContext, hidden: bool = False,
                             user: ipy.User | ipy.Member | None = None) -> None:
        await ctx.defer(ephemeral=hidden)
        try:
            wallet = await self._wallet(ctx, user_id=str(user.id) if user is not None else None)
            embed, controls = await self._balance_view(ctx, wallet, user or ctx.author)
            await ctx.send(embed=embed, components=controls, ephemeral=hidden)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)

    async def _balance_view(self, ctx: ipy.InteractionContext, wallet: TokenWallet,
                            subject: ipy.User | ipy.Member | None) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
        available, debt = await wallet_summary(wallet)
        embed = ipy.Embed(title="**Tokens**", color=embed_color(), author=profile_author(subject),
                          description=f"**Available:** {available:,} {TOKEN_EMOJI}"
                          + (f"\n**Debt:** {debt:,} {TOKEN_EMOJI}" if debt else ""))
        embed.add_field(name="__**Bets**__", value=betting_lines((await betting_stats(wallet_id=wallet.id)).get(wallet.id)))
        lines = await open_bet_lines(wallet, await member_guild(ctx))
        add_line_fields(embed, "__**Open Bets**__", lines)
        stakes = await ParticipantStake.find({"wallets": wallet.id, "state": "locked"}).to_list()
        if stakes:
            total = sum(stake.committed_amount(user) for stake in stakes
                        for user, wallet_id in zip(stake.users, stake.wallets or ()) if wallet_id == wallet.id)
            embed.add_field(name="**Match Stakes**", value=f"{total:,} {TOKEN_EMOJI}")
        embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
        history = ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="History", emoji="📜",
                             custom_id=f"tokenhistory|{ctx.author.id}|{wallet.user_id}")
        controls = [ipy.ActionRow(history)]
        # Only the wallet's owner can bet from it; the pick opens the Final's bet view, which rechecks the match.
        if wallet.user_id == str(ctx.author.id) and (options := await bet_options(wallet)):
            controls.insert(0, ipy.ActionRow(ipy.StringSelectMenu(
                *options, placeholder="⚔️ Choose a match to bet on", custom_id=f"tokenbet|{ctx.author.id}")))
        return embed, controls

    @ipy.component_callback(re.compile(r"^token(history|balance)\|\d+\|\d+$"))
    @ignore_repeated_clicks
    async def token_balance_control(self, ctx: ipy.ComponentContext) -> None:
        """History turns the balance into its history; Back turns any history page into the current balance."""
        name, owner, wallet_user = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(OTHER_PLAYERS_VIEW, ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        try:
            if name == "tokenhistory":
                await self._history(ctx, 1, user_id=wallet_user, edit=True)
                return
            wallet = await self._wallet(ctx, user_id=wallet_user)
            embed, controls = await self._balance_view(ctx, wallet, await self._wallet_user(ctx, wallet))
            await ctx.edit_origin(embed=embed, components=controls)
        except (FinalError, InvalidPageError) as error:
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")

    async def _history(self, ctx: ipy.SlashContext | ipy.ComponentContext | ipy.ModalContext, page: int | str,
                       *, user_id: str | None = None, edit: bool = False, hidden: bool = True) -> None:
        wallet = await self._wallet(ctx, user_id=user_id)
        entries = await TokenLedgerEntry.find({"wallet_id": wallet.id, "kind": {"$ne": "identity"}}).sort(
            [("created_at", -1), ("_id", -1)]).to_list()
        total_pages = math.ceil(len(entries) / 10)
        pages = max(1, total_pages)
        page = clamp_page(page, pages) if isinstance(page, int) else parse_page_number(page, total_pages)
        selected = entries[(page - 1) * 10:page * 10]
        scopes = await market_scopes({entry.market_id for entry in selected if entry.market_id})
        subject = await self._wallet_user(ctx, wallet)
        embed = ipy.Embed(title="**Token History**", color=embed_color(), author=profile_author(subject), description="\n".join(
            f"`{ledger_label(entry)}`" + ("" if entry.kind == "item_adjust" else f" {entry.amount:+,} {TOKEN_EMOJI}")
            + (f" · {scopes[entry.market_id]}" if entry.market_id in scopes else "")
            + f" · {ipy.Timestamp.fromtimestamp(entry.created_at).format(ipy.TimestampStyles.RelativeTime)}"
            for entry in selected) or "No token activity.")
        embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
        owner = str(ctx.author.id)
        target_suffix = f"|{wallet.user_id}" if wallet.user_id != owner else ""
        controls = [
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 1,
                       custom_id=f"tokenpage|{owner}|{page - 1}{target_suffix}"),
            build_page_button(page, pages, f"tokenjump|{owner}|{pages}{target_suffix}", disabled=not entries),
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page == pages,
                       custom_id=f"tokenpage|{owner}|{page + 1}{target_suffix}"),
            ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Back",
                       custom_id=f"tokenbalance|{owner}|{wallet.user_id}"),
        ]
        if edit:
            if isinstance(ctx, ipy.ModalContext):
                await ctx.edit(ctx.message, embed=embed, components=controls)
            else:
                await ctx.edit_origin(embed=embed, components=controls)
        else:
            await ctx.send(embed=embed, components=controls, ephemeral=hidden)

    async def _adjust(self, ctx: ipy.SlashContext, player: ipy.User, amount: int, verb: str) -> None:
        await ctx.defer(ephemeral=True)
        try:
            if ctx.guild_id not in GUILD_IDS:
                raise FinalError("Use token commands in the Final's server.")
            wallet = await adjust_balance(str(player.id), amount, str(ctx.author.id), f"adjust:{ctx.id}")
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        name = (await member_names(await member_guild(ctx), [str(player.id)], include_wishlist_tab=True))[str(player.id)]
        await ctx.send(f"{SUCCESS_EMOJI} {verb} {abs(amount):,} {TOKEN_EMOJI} {'to' if amount > 0 else 'from'} {name}. "
                       f"Available: {max(wallet.balance, 0):,} {TOKEN_EMOJI}", ephemeral=True)

    @tokens.subcommand(sub_cmd_name="add", sub_cmd_description="Add tokens to a player's wallet")
    @ipy.slash_option(name="player", description="The player", opt_type=ipy.OptionType.USER, required=True)
    @ipy.slash_option(name="amount", description="Tokens to add", opt_type=ipy.OptionType.INTEGER, required=True,
                      min_value=1, max_value=1_000_000)
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def tokens_add(self, ctx: ipy.SlashContext, player: ipy.User, amount: int):
        await self._adjust(ctx, player, amount, "Added")

    @tokens.subcommand(sub_cmd_name="remove", sub_cmd_description="Remove tokens from a player's wallet")
    @ipy.slash_option(name="player", description="The player", opt_type=ipy.OptionType.USER, required=True)
    @ipy.slash_option(name="amount", description="Tokens to remove", opt_type=ipy.OptionType.INTEGER, required=True,
                      min_value=1, max_value=1_000_000)
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def tokens_remove(self, ctx: ipy.SlashContext, player: ipy.User, amount: int):
        await self._adjust(ctx, player, -amount, "Removed")

    async def _adjust_item(self, ctx: ipy.SlashContext, change: ItemAdjustment) -> None:
        await ctx.defer(ephemeral=True)
        try:
            if ctx.guild_id not in GUILD_IDS:
                raise FinalError("Use token commands in the Final's server.")
            if not any(ctx.author.has_role(role) for role in LVL1_ROLES):
                raise FinalError("You do not have permission to run this command!")
            wallet = await adjust_items(change)
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        verb, direction = ("Gave", "to") if change.quantity > 0 else ("Removed", "from")
        await ctx.send(f"{SUCCESS_EMOJI} {verb} {abs(change.quantity):,} × {ITEMS[change.item].name} "
                       f"{direction} <@{change.user_id}>. In inventory: {wallet.inventory.get(change.item, 0):,}.",
                       ephemeral=True)

    @tokens.subcommand(sub_cmd_name="give-item", sub_cmd_description="Give inventory items to a player")
    @ipy.slash_option(name="player", description="The player", opt_type=ipy.OptionType.USER, required=True)
    @ipy.slash_option(name="item", description="The item", opt_type=ipy.OptionType.STRING, required=True,
                      choices=[ipy.SlashCommandChoice(name=listing.name, value=item.value) for item, listing in ITEMS.items()])
    @ipy.slash_option(name="amount", description="Number of items", opt_type=ipy.OptionType.INTEGER,
                      min_value=1, max_value=1_000_000)
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def tokens_give_item(self, ctx: ipy.SlashContext, player: ipy.User, item: str, amount: int = 1) -> None:
        await self._adjust_item(ctx, ItemAdjustment(str(player.id), TokenItem(item), amount,
                                                   str(ctx.author.id), f"item-adjust:{ctx.id}"))

    @tokens.subcommand(sub_cmd_name="remove-item", sub_cmd_description="Remove inventory items from a player")
    @ipy.slash_option(name="player", description="The player", opt_type=ipy.OptionType.USER, required=True)
    @ipy.slash_option(name="item", description="The item", opt_type=ipy.OptionType.STRING, required=True,
                      choices=[ipy.SlashCommandChoice(name=listing.name, value=item.value) for item, listing in ITEMS.items()])
    @ipy.slash_option(name="amount", description="Number of items", opt_type=ipy.OptionType.INTEGER,
                      min_value=1, max_value=1_000_000)
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def tokens_remove_item(self, ctx: ipy.SlashContext, player: ipy.User, item: str, amount: int = 1) -> None:
        await self._adjust_item(ctx, ItemAdjustment(str(player.id), TokenItem(item), -amount,
                                                   str(ctx.author.id), f"item-adjust:{ctx.id}"))

    @ipy.component_callback(re.compile(r"^tokenpage\|.+$"))
    @ignore_repeated_clicks
    async def token_page(self, ctx: ipy.ComponentContext):
        _, owner, page, *target_ids = ctx.custom_id.split("|")
        try:
            if owner != str(ctx.author.id):
                raise FinalError("This history belongs to another user.")
            await self._history(ctx, int(page), user_id=target_ids[0] if target_ids else None, edit=True)
        except (FinalError, InvalidPageError) as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)

    @ipy.component_callback(re.compile(r"^tokenjump\|.+$"))
    @ignore_repeated_clicks
    async def token_jump(self, ctx: ipy.ComponentContext):
        _, owner, *_ = ctx.custom_id.split("|")
        if owner != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} This history belongs to another user.", ephemeral=True)
            return
        await ctx.send_modal(build_page_jump_modal(ctx.custom_id.replace("tokenjump|", "tokenjumpmodal|", 1)))

    @ipy.modal_callback(re.compile(r"^tokenjumpmodal\|.+$"))
    @ignore_repeated_clicks
    async def token_jump_modal(self, ctx: ipy.ModalContext, page: str):
        _, owner, _, *target_ids = ctx.custom_id.split("|")
        try:
            if owner != str(ctx.author.id):
                raise FinalError("This history belongs to another user.")
            await self._history(ctx, page, user_id=target_ids[0] if target_ids else None, edit=ctx.message is not None)
        except (FinalError, InvalidPageError) as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)


def setup(bot):
    TokenCommands(bot)
