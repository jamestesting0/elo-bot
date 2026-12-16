from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import interactions as ipy

from elo_bot.config.emojis import (
    CLAN_EMOJI,
    CROSS_EMOJI,
    ERROR_EMOJI,
    IMPORTANT_EMOJI,
    LOADING_EMOJI,
    SUCCESS_EMOJI,
    TOKEN_EMOJI,
    TOKEN_ITEM_EMOJIS,
)
from elo_bot.config.presentation import CLAN_LINK_PREFIX, FOOTER_TEXT, GREEN_COLOR, RED_COLOR
from elo_bot.core.finals import is_final_match
from elo_bot.core.match_results import is_valid_complete_match_result
from elo_bot.core.token_items import ITEMS, TokenItem
from elo_bot.db import BaseLink, Match
from elo_bot.db.practice_retry_models import PracticeRetry
from elo_bot.db.token_models import TokenWallet
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.mentions import mention_user

CANCEL_PREFIX = "practice_retry_cancel"
FINISH_PREFIX = "practice_retry_finish"
REINVITE_PREFIX = "practice_retry_reinvite"
PRACTICE_WINDOW_SECONDS = 10 * 60
ETA_NOTICE_THRESHOLD_SECONDS = 30


@dataclass(frozen=True, slots=True)
class RetryEligibility:
    caller_index: int
    opponent_index: int
    district_index: int
    district: str
    base: BaseLink


@dataclass(frozen=True, slots=True)
class RetryPaymentPlan:
    kind: Literal["card", "tokens"]
    price: int
    owned_cards: int
    available_tokens: int


def is_helper_assigned_base(base: BaseLink | None) -> bool:
    """Only Helper-drawn catalog bases carry a public `base_quality`; user submissions and presets leave it None."""
    return base is not None and bool(base.link) and bool(base.base_quality) and base.base_quality != "Private"


def has_recorded_player_result(match: Match, player_index: int) -> bool:
    if len(match.participants) <= player_index:
        return False
    results = match.participants[player_index].result
    return (
        len(results) == 3
        and all(isinstance(score, str) and bool(score) for score in results)
        and is_valid_complete_match_result("\n".join(results), 3)
    )


def preferred_retry_clan(match: Match, caller_index: int) -> str | None:
    """Prefer the clan where the player hit their match so they don't need to hop clans when it's free."""
    side = caller_index if match.is_war else 0
    return (match.host_clans or [None, None])[side]


def check_match_retry_eligibility(match: Match | None, user_id: str, district: str) -> RetryEligibility | str:
    """Validate match-level retry rules (normal/challenge only, Helper bases only, caller's result recorded)."""
    if match is None:
        return "Use `/match retry` in your match thread."
    if is_final_match(match):
        return "Practice retries are only available for normal matches and challenges, not Finals."
    participants = match.participants[:2]
    caller_index = next((idx for idx, p in enumerate(participants) if p.user_id == user_id), None)
    if caller_index is None or len(participants) < 2:
        return "Only a match participant can retry a district from this match."
    if match.is_autowin or match.autowin_winner_id is not None:
        return "Practice retries are not available for auto-win matches."
    if not has_recorded_player_result(match, caller_index):
        return "Wait until your match result is recorded before retrying a district."
    if district not in match.final_districts:
        return f"**{district}** is not one of this match's districts."
    district_index = match.final_districts.index(district)
    opponent_index = 1 - caller_index
    opponent_bases = match.participants[opponent_index].bases
    base = opponent_bases[district_index] if district_index < len(opponent_bases) else None
    if base is None or not base.link:
        return f"No base is recorded for **{district}** in this match."
    if not is_helper_assigned_base(base):
        return (
            f"**{district}** used a player-submitted or preset base. "
            "Practice retries are only available on Helper bases."
        )
    return RetryEligibility(
        caller_index=caller_index,
        opponent_index=opponent_index,
        district_index=district_index,
        district=district,
        base=base,
    )


def plan_retry_payment(wallet: TokenWallet) -> RetryPaymentPlan | str:
    """Choose inventory card first, otherwise require enough debt-free tokens to auto-buy and consume one card."""
    price = ITEMS[TokenItem.RETRY].price
    owned = wallet.inventory.get(TokenItem.RETRY, 0)
    if owned >= 1:
        return RetryPaymentPlan("card", price, owned, max(wallet.balance, 0))
    if wallet.balance >= price:
        return RetryPaymentPlan("tokens", price, 0, wallet.balance)
    if wallet.balance < 0:
        return (
            f"You need a Retry Card or {price:,} {TOKEN_EMOJI} "
            f"(Available: 0 {TOKEN_EMOJI} · Debt: {abs(wallet.balance):,} {TOKEN_EMOJI})."
        )
    return f"You need a Retry Card or {price:,} {TOKEN_EMOJI} (Available: {wallet.balance:,} {TOKEN_EMOJI})."


def confirmation_prompt_text(district: str, payment: RetryPaymentPlan, estimate_start_at: float | None, now: float) -> str:
    emoji = TOKEN_ITEM_EMOJIS.get(TokenItem.RETRY)
    card_label = f"{emoji} Retry Card" if emoji else "Retry Card"
    if payment.kind == "card":
        cost = f"**Cost:** `1` × {card_label} *(Owned: `{payment.owned_cards:,}`)*"
    else:
        cost = (
            f"**Cost:** {payment.price:,} {TOKEN_EMOJI} "
            f"*(auto-buys and uses `1` × {card_label} · Available: {payment.available_tokens:,} {TOKEN_EMOJI})*"
        )
    lines = [
        f"**Practice Retry · {district}**",
        "Practice this Helper base once. Attacks do not affect match results.",
        cost,
    ]
    if estimate_start_at is not None and estimate_start_at > now + ETA_NOTICE_THRESHOLD_SECONDS:
        start_time = ipy.Timestamp.fromtimestamp(int(estimate_start_at)).format(ipy.TimestampStyles.RelativeTime)
        lines.append(f"*Helper queue wait: estimated start {start_time}.*")
    return "\n".join(lines)


def clan_link(name: str, tag: str) -> str:
    url = CLAN_LINK_PREFIX + quote(tag.removeprefix("#"), safe="")
    return f"[{name} ({tag})]({url})"


def cancel_button(record_id: object) -> ipy.ActionRow:
    return ipy.ActionRow(ipy.Button(
        style=ipy.ButtonStyle.DANGER,
        label="Cancel",
        emoji=CROSS_EMOJI,
        custom_id=f"{CANCEL_PREFIX}|{record_id}",
    ))


def active_controls(record_id: object) -> ipy.ActionRow:
    return ipy.ActionRow(
        ipy.Button(
            style=ipy.ButtonStyle.SECONDARY,
            label="Finish",
            custom_id=f"{FINISH_PREFIX}|{record_id}",
        ),
        ipy.Button(
            style=ipy.ButtonStyle.SECONDARY,
            label="Re-invite",
            emoji=CLAN_EMOJI,
            custom_id=f"{REINVITE_PREFIX}|{record_id}",
        ),
    )


def refund_notice(record: PracticeRetry) -> str:
    if record.payment_kind == "card":
        return "Retry Card returned to inventory."
    return f"{record.payment_price:,} {TOKEN_EMOJI} refunded."


def _base_embed(record: PracticeRetry, *, title: str, description: str | None, color: int) -> ipy.Embed:
    player = mention_user(None, record.user_id, display_name=record.player_name or None)
    embed = ipy.Embed(title=title, description=description, color=color)
    embed.add_field(name="**Player**", value=player)
    embed.add_field(name="**District**", value=record.district)
    embed.add_field(name="**Host Clan**", value=clan_link(record.clan_name, record.clan_tag))
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    return embed


def progress_embed(record: PracticeRetry, job_status: str, last_event: str | None) -> ipy.Embed:
    detail = f" {last_event}" if last_event else ""
    description = f"{LOADING_EMOJI} Helper job `{record.job_id}` is {job_status}.{detail}"
    return _base_embed(record, title="**Practice Retry**", description=description, color=embed_color())


def ready_embed(record: PracticeRetry) -> ipy.Embed:
    assert record.expires_at is not None
    expiry = ipy.Timestamp.fromtimestamp(int(record.expires_at)).format(ipy.TimestampStyles.RelativeTime)
    description = (
        f"{SUCCESS_EMOJI} Challenge ready · clan releases {expiry}.\n\n"
        "*Practice attacks do not affect match results. Click **Finish** when you are done.*"
    )
    return _base_embed(record, title="**Practice Retry**", description=description, color=GREEN_COLOR)


def ended_embed(record: PracticeRetry) -> ipy.Embed:
    return _base_embed(record, title="**Practice Ended**", description=None, color=RED_COLOR)


def failure_embed(record: PracticeRetry, reason: str, *, cancelled: bool = False) -> ipy.Embed:
    emoji = IMPORTANT_EMOJI if cancelled else ERROR_EMOJI
    color = embed_color() if cancelled else RED_COLOR
    title = "**Practice Cancelled**" if cancelled else "**Practice Failed**"
    return _base_embed(record, title=title, description=f"{emoji} {reason} {refund_notice(record)}", color=color)


def uncertain_embed(record: PracticeRetry, detail: str) -> ipy.Embed:
    description = (
        f"{IMPORTANT_EMOJI} {detail} The practice challenge may still post — "
        "contact a manager if it does not appear."
    )
    return _base_embed(record, title="**Practice Retry**", description=description, color=embed_color())


def uncertain_text(record: PracticeRetry, detail: str) -> str:
    return (
        f"{IMPORTANT_EMOJI} {detail} The practice challenge may still post in "
        f"**{clan_link(record.clan_name, record.clan_tag)}** — contact a manager if it does not appear."
    )


def failure_text(record: PracticeRetry, reason: str) -> str:
    return f"{ERROR_EMOJI} {reason} {refund_notice(record)}"
