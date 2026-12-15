from dataclasses import dataclass, field

import anyio
import interactions as ipy

from elo_bot.config.emojis import BASE_QUALITY_EMOJIS, CROSS_EMOJI, TICK_EMOJI
from elo_bot.core.base_review import ApprovedMove, MIN_ATTACKERS, Review, ReviewEntry
from elo_bot.core.links import format_base_link
from elo_bot.db import BaseLayout
from elo_bot.discord.embeds import embed_color, v2_footer_text
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.pagination import build_page_button

CATEGORIES = ("Recommended", "Worth Reviewing", "Blocked", "Declined", "Approved")
SUMMARY = len(CATEGORIES)


@dataclass(frozen=True, slots=True)
class ReviewSession:
    owner: int
    expires: float
    report: Review
    district: str | None = None
    quality: str | None = None
    direction: str | None = None
    displayed: tuple[int, str, str, int] | None = None
    scores: dict[str, int] = field(default_factory=dict)
    lock: anyio.Lock = field(default_factory=anyio.Lock)

    def rows(self, category: int) -> list[ReviewEntry]:
        if category == SUMMARY:
            return []
        if CATEGORIES[category] == "Approved":
            return list(self.report.approved)
        return [row for row in self.report.proposals if row.category == CATEGORIES[category]]


def _summary(session: ReviewSession, *, completed: bool) -> str:
    report = session.report
    scope = ["**Scope**", session.district or "All Districts",
             f"{session.quality} Tier" if session.quality else "All Tiers"]
    if session.direction:
        scope.append(f"{session.direction} Only")
    scope.append(f"Through Season {report.season} · Read-only" if report.season is not None else "All History")
    moves = [item for item in report.proposals if not item.blocked and not item.declined]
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
    elif any(not item.declined for item in report.proposals):
        summary = "All remaining changes are blocked."
    elif report.entries:
        summary = "All suggestions reviewed."
    elif not report.evaluated:
        summary = "No bases match these filters."
    elif not report.eligible and not report.historical:
        summary = f"No base has enough history yet ({MIN_ATTACKERS} distinct attackers)."
    else:
        summary = "No tier changes suggested."
    return "\n".join([*scope, "", summary])


def decision_actor(row: ReviewEntry, base: BaseLayout) -> str | None:
    if isinstance(row, ApprovedMove):
        return row.actor
    return base.declined_by if row.declined else None


def _details(row: ReviewEntry, base: BaseLayout, builder: ipy.Member | None, elo: int | None,
             reviewer: ipy.Member | None) -> str:
    source = row.layout.quality
    current = f"{BASE_QUALITY_EMOJIS[source]} **{source}**"
    target = f"{BASE_QUALITY_EMOJIS[row.target]} **{row.target}**"
    if row.pool_sizes:
        current += f" ({row.pool_sizes[0]})"
        target += f" ({row.pool_sizes[1]})"
    approved = isinstance(row, ApprovedMove)
    if approved:
        current, target = target, current
    name = mention_user(builder, base.builder_id, mention_type="Builder")
    lines = [f"{current} → {target}", f"{name} · {format_base_link(base.link)}"]
    if actor := decision_actor(row, base):
        who = mention_user(reviewer, actor, display_name=None if reviewer else "Unknown Manager")
        at = row.at if approved else base.declined_at
        when = f" · <t:{int(at)}:R>" if at else ""
        lines.append(f"{'Approved' if approved else 'Declined'} by {who}{when}")
    entries = row.layout.entries
    count = "1 entry" if entries == 1 else f"{entries:,} entries"
    score = f"`{elo}`" if elo is not None else "Unavailable"
    lines.extend(["", "**Stats**", f"Elo: {score} · {count}"])
    if approved:
        if row.blocked:
            lines.extend(["", f"**Undo blocked** · {row.blocked}"])
        return "\n".join(lines)
    lines.extend([
        f"Adjusted Hitrate: `{row.adjusted:.2f}⭐`",
        f"Hitrate Cutoff: `{row.boundary:.2f}⭐`",
        "",
        "**Notes**",
    ])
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
        reviewer: ipy.Member | None = None, completed: bool = False,
) -> list[ipy.BaseComponent]:
    report = session.report
    rows = session.rows(category)
    row = rows[index] if rows else None
    title = row.layout.district if row else "Base Tier Review"
    header = [f"## {title}"]
    if row is None:
        header.append(_summary(session, completed=completed and not report.proposals))
    elif report.season is not None:
        header.append(f"Through Season {report.season} · Read-only")
    contents = []
    if notice:
        contents.append(ipy.TextDisplayComponent(notice))
    contents.append(ipy.TextDisplayComponent("\n".join(header)))
    if not row and report.entries:
        contents.append(_category_menu(token, session, category))
    prefix = f"tier_review|{token}|{category}"
    if row:
        if base:
            details = _details(row, base, builder, session.scores.get(row.layout.id), reviewer)
            contents.append(ipy.TextDisplayComponent(details))
            contents.append(ipy.MediaGalleryComponent([ipy.MediaGalleryItem(ipy.UnfurledMediaItem(url=base.image_url))]))
            actions = []
            if report.season is None:
                target = f"{token}|{category}|{index}|{base.id}"
                if isinstance(row, ApprovedMove):
                    if not row.blocked:
                        actions.append(ipy.Button(style=ipy.ButtonStyle.DANGER, label="Undo",
                                                  custom_id=f"tier_undo|{target}"))
                elif row.declined:
                    actions.append(ipy.Button(style=ipy.ButtonStyle.DANGER, label="Undo",
                                              custom_id=f"tier_restore|{target}"))
                elif not row.blocked:
                    actions.extend([
                        ipy.Button(style=ipy.ButtonStyle.SUCCESS, label="Approve", emoji=TICK_EMOJI,
                                   custom_id=f"tier_approve|{target}"),
                        ipy.Button(style=ipy.ButtonStyle.DANGER, label="Decline", emoji=CROSS_EMOJI,
                                   custom_id=f"tier_decline|{target}"),
                    ])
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
    return [card, _category_menu(token, session, category), pager]
