"""The view of one Final betting market: who bet on each player, how much, and what the winners got."""
from typing import Final

import interactions as ipy

from elo_bot.config.emojis import TOKEN_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.core.finals import FinalError, newest_round_first
from elo_bot.db import EloFinal
from elo_bot.db.token_models import FinalBet, FinalBettingMarket
from elo_bot.discord.embeds import footer_image
from elo_bot.discord.mentions import fetch_members, mention_user
from elo_bot.discord.pagination import build_page_button
from elo_bot.features.finals.embeds import final_embed
from elo_bot.features.finals.labels import market_label, pairing_label
from elo_bot.features.tokens.presentation import market_summary, pool_shares

PAGE_SIZE = 15
# Bets stay hidden while a market is open.
VIEWABLE_STATES: Final = ("CLOSED", "SETTLING", "CORRECTING", "PAID", "REFUNDED")


async def viewable_markets(final: EloFinal) -> list[FinalBettingMarket]:
    """The Final's current markets whose bets can be shown, newest round first."""
    rows = await FinalBettingMarket.find({"final_id": str(final.id), "state": {"$in": list(VIEWABLE_STATES)}}).to_list()
    current = [market for market in rows if (node := final.nodes.get(market.node_id))
               and node.contestant_revision == market.contestant_revision]
    return sorted(current, key=lambda market: newest_round_first(market.node_id))


async def side_bets(market: FinalBettingMarket) -> dict[str, list[FinalBet]]:
    """Each contestant's active bets, largest stake first."""
    bets = await FinalBet.find({"market_id": market.id, "active": True}).to_list()
    return {contestant: sorted((bet for bet in bets if bet.contestant == contestant),
                               key=lambda bet: (-bet.amount, bet.id))
            for contestant in market.contestants}


def winner_profits(market: FinalBettingMarket) -> dict[str, int]:
    """Each winning wallet's profit (payout minus stake) once the market is paid."""
    if market.state != "PAID" or not market.generations:
        return {}
    paid = market.generations[-1]
    return {wallet: payout - market.stakes[wallet].amount
            for wallet, payout in paid.allocations.items() if wallet in market.stakes}


def page_count(bets: list[FinalBet]) -> int:
    return max(1, -(-len(bets) // PAGE_SIZE))


async def bets_view(final: EloFinal, market: FinalBettingMarket, owner: str, side: int, page: int,
                    guild: ipy.Guild) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    """One page of the bets on one contestant; bets stay hidden while the market is open."""
    if market.state == "OPEN":
        raise FinalError("Bets are shown once betting closes.")
    bets = await side_bets(market)
    contestant = market.contestants[side]
    rows = bets[contestant]
    pages = page_count(rows)
    page = min(max(page, 1), pages)
    shown = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    members = await fetch_members(guild, dict.fromkeys([*market.contestants, *(bet.user_id for bet in shown)]))
    names = {user: final.player_nicknames.get(user) or getattr(members.get(user), "display_name", None) or user
             for user in market.contestants}
    profits = winner_profits(market)
    pool = market.pools.get(contestant, 0)
    shares = pool_shares(market)
    share = f" ({shares[contestant]}%)" if shares else ""
    lines = [market_summary(final, market, members), "",
             # The title already names the player these bets are on.
             f"{len(rows)} {'bet' if len(rows) == 1 else 'bets'} · {pool:,} {TOKEN_EMOJI}{share}", ""]
    for rank, bet in enumerate(shown, start=(page - 1) * PAGE_SIZE + 1):
        profit = profits.get(bet.wallet_id)
        payout = f" → +{profit:,} {TOKEN_EMOJI}" if profit is not None else ""
        lines.append(f"{rank}. {mention_user(members.get(bet.user_id), bet.user_id)} · "
                     f"{bet.amount:,} {TOKEN_EMOJI}{payout}")
    if not rows:
        lines.append("No bets on this player.")
    embed = final_embed(final.season_number, f"{market.node_id} · Bets on {names[contestant]}",
                        description="\n".join(lines))
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    prefix = f"betview|{owner}|{market.id}"
    controls = [
        ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=pairing_label(final, final.nodes[other.node_id])[:100], value=other.id,
                                     description=market_label(other), default=other.id == market.id)
              for other in await viewable_markets(final)),
            placeholder="🔍 Select a match", custom_id=f"{prefix}|match",
        )),
        ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=f"Bets on {names[user]} ({len(bets[user])})"[:100], value=str(index),
                                     default=index == side)
              for index, user in enumerate(market.contestants)),
            placeholder="👥 Select a player", custom_id=f"{prefix}|side",
        )),
        ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 1,
                       custom_id=f"{prefix}|{side}|{page - 1}"),
            build_page_button(page, pages, f"betviewjump|{owner}|{market.id}|{side}"),
            ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page == pages,
                       custom_id=f"{prefix}|{side}|{page + 1}"),
        ),
    ]
    return embed, controls
