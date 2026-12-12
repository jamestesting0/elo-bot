from dataclasses import dataclass, field

import anyio
import interactions as ipy

from elo_bot.config.emojis import BASE_QUALITY_EMOJIS, TICK_EMOJI
from elo_bot.core.base_review import MIN_ATTACKERS, Proposal, Review
from elo_bot.core.links import format_base_link
from elo_bot.db import BaseLayout
from elo_bot.discord.embeds import embed_color, v2_footer_text
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.pagination import build_page_button

CATEGORIES = ("Recommended", "Worth Reviewing", "Blocked")
SUMMARY = len(CATEGORIES)


@dataclass(frozen=True, slots=True)
class ReviewSession:
    owner: int
    expires: float
    report: Review
    district: str | None = None
    quality: str | None = None
    direction: str | None = None
    displayed: tuple[str, str, int] | None = None
    lock: anyio.Lock = field(default_factory=anyio.Lock)

    def rows(self, category: int) -> list[Proposal]:
        if category == SUMMARY:
            return []
        return [row for row in self.report.proposals if row.category == CATEGORIES[category]]


def _summary(session: ReviewSession, *, completed: bool) -> str:
    report = session.report
    scope = ["**Scope**", session.district or "All Districts",
             f"{session.quality} Tier" if session.quality else "All Tiers"]
    if session.direction:
        scope.append(f"{session.direction} Only")
    scope.append(f"Through Season {report.season} · Read-only" if report.season is not None else "All History")
    moves = [item for item in report.proposals if not item.blocked]
    if completed:
        summary = "All suggestions reviewed."
    elif moves:
        up = sum(item.direction == "Promotions" for item in moves)
        down = len(moves) - up
        totals = ["**Suggested Changes**"]
        if up:
            totals.append(f"↑ **{up}** promotion{'s' if up != 1 else ''}")
        if down:
            totals.append(f"↓ **{down}** demotion{'s' if down != 1 else ''}")
        summary = "\n".join(totals)
    elif report.proposals:
        summary = "All remaining changes are blocked."
    elif not report.evaluated:
        summary = "No bases match these filters."
    elif not report.eligible and not report.historical:
        summary = f"No base has enough history yet ({MIN_ATTACKERS} distinct attackers)."
    else:
        summary = "No tier changes suggested."
    return "\n".join([*scope, "", summary])


def _details(row: Proposal, base: BaseLayout, builder: ipy.Member | None) -> str:
    source = row.layout.quality
    current = f"{BASE_QUALITY_EMOJIS[source]} **{source}**"
    target = f"{BASE_QUALITY_EMOJIS[row.target]} **{row.target}**"
    if row.pool_sizes:
        current += f" ({row.pool_sizes[0]})"
        target += f" ({row.pool_sizes[1]})"
    name = mention_user(builder, base.builder_id, mention_type="Builder")
    lines = [
        f"{current} → {target}",
        f"{name} · {format_base_link(base.link)}",
        "",
        "**Stats**",
        f"Attacker-adjusted Hitrate: `{row.adjusted:.2f}⭐`",
        f"Hitrate Cutoff: `{row.boundary:.2f}⭐`",
        "",
        "**Notes**",
    ]
    if row.blocked:
        lines.append(f"- **Blocked** · {row.blocked}")
    if row.historical:
        if row.layout.tier_revision:
            lines.append(f"- {row.attackers} attackers since the tier change.")
        else:
            lines.append(f"- Full history of {row.attackers} attackers.")
        if row.recent_attackers:
            lines.append(f"- Recent verified attacks from {row.recent_attackers} of {row.attackers}.")
        else:
            lines.append("- No recent verified attacks.")
    elif row.blocked:
        lines.append(f"- {row.attackers} attackers with recent verified attacks.")
    else:
        lines.append(f"- Passed **{row.consistent}/{row.attackers}** checks with one attacker removed.")
    return "\n".join(lines)


def _category_menu(token: str, session: ReviewSession, category: int) -> ipy.ActionRow:
    options = []
    if category != SUMMARY:
        options.append(ipy.StringSelectOption(label="Summary", value=str(SUMMARY)))
    for index, name in enumerate(CATEGORIES):
        count = len(session.rows(index))
        if count:
            options.append(ipy.StringSelectOption(label=f"{name} ({count})", value=str(index), default=index == category))
    return ipy.ActionRow(ipy.StringSelectMenu(
        *options, custom_id=f"tier_category|{token}", placeholder="📋 Select a review category",
    ))


def review_components(
        token: str, session: ReviewSession, category: int = SUMMARY, index: int = 0,
        base: BaseLayout | None = None, notice: str = "", *, builder: ipy.Member | None = None,
) -> list[ipy.BaseComponent]:
    report = session.report
    rows = session.rows(category)
    row = rows[index] if rows else None
    title = row.layout.district if row else "Base Tier Review"
    header = [f"## {title}"]
    if row is None:
        header.append(_summary(session, completed=bool(notice) and not report.proposals))
    elif report.season is not None:
        header.append(f"Through Season {report.season} · Read-only")
    contents = []
    if notice:
        contents.append(ipy.TextDisplayComponent(notice))
    contents.append(ipy.TextDisplayComponent("\n".join(header)))
    if report.proposals:
        contents.append(_category_menu(token, session, category))
    prefix = f"tier_review|{token}|{category}"
    if row:
        if base:
            contents.append(ipy.TextDisplayComponent(_details(row, base, builder)))
            contents.append(ipy.MediaGalleryComponent([ipy.MediaGalleryItem(ipy.UnfurledMediaItem(url=base.image_url))]))
            actions = []
            if not row.blocked and report.season is None:
                actions.append(ipy.Button(
                    style=ipy.ButtonStyle.SUCCESS, label="Approve", emoji=TICK_EMOJI,
                    custom_id=f"tier_approve|{token}|{category}|{index}|{base.id}",
                ))
            actions.append(ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Defenses",
                                      custom_id=f"{prefix}|{index}|log"))
            contents.append(ipy.ActionRow(*actions))
        else:
            contents.append(ipy.TextDisplayComponent("This base changed or is unavailable. Run `/base review` again."))
    contents.append(ipy.TextDisplayComponent(v2_footer_text()))
    card = ipy.ContainerComponent(*contents, accent_color=embed_color())
    if not row:
        return [card]
    pager = ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=index == 0,
                   custom_id=f"{prefix}|{max(0, index - 1)}|prev"),
        build_page_button(index + 1, len(rows), f"{prefix}|jump"),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=index + 1 == len(rows),
                   custom_id=f"{prefix}|{index + 1}|next"),
    )
    return [card, pager]
