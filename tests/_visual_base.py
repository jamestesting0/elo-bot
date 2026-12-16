"""Visual review screens for base lists, leaderboards and `/base edit`."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

import elo_bot.extensions.base.leaderboard as leaderboard_module
import elo_bot.extensions.base.listing as listing_module
import elo_bot.extensions.base.manage as manage_module
import elo_bot.extensions.base.review as review_module
from elo_bot.config.presentation import ASSETS_URL
from elo_bot.core.base_review import ApprovedMove, Proposal, Review, ReviewLayout
from elo_bot.db import BaseLayout
from elo_bot.extensions.base import BaseCommands
from elo_bot.features.bases.layouts.review_ui import ReviewSession, review_components
from elo_bot.features.bases.layouts.list_view import BaseListState
from elo_bot.features.bases.layouts.queries import BaseLeaderboardRow
from elo_bot.features.bases.layouts.ratings import BaseRating, RatingSnapshot
from tests._visual import screen

NOW = 1_796_644_800  # 2026-12-07 12:00 UTC, the catalog's clock
USERS = {"400000000000000004": "Ember", "400000000000000005": "Atlas", "400000000000000006": "Quill",
         "400000000000000003": "Rook"}
# (builder, attacks, average stars, average destruction)
ROWS = [("400000000000000004", 41, 1.37, 71.20), ("400000000000000006", 33, 1.52, 74.85),
        ("400000000000000005", 58, 1.61, 77.02), ("400000000000000003", 12, 1.75, 80.41)]
LINK = "https://link.clashofclans.com/en?action=OpenLayout&id=TH13%3ACC%3A7%3AAAAAA"


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.fetch_user = AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, display_name=USERS[user]))
    return bot


def base_leaderboard(metric="Hitrate") -> dict:
    rows = [BaseLeaderboardRow(builder_id=user, records=[["attacker", stars, destruction]] * attacks)
            for user, attacks, stars, destruction in ROWS]
    cog = BaseCommands(_bot())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    ratings = {i: BaseRating(i, "Golem Quarry", "Excellent", user, score, attackers)
               for i, ((user, attackers, _, _), score) in enumerate(zip(ROWS, (1184, 1050, 1112, 1001), strict=True))}
    cog._base_ratings.load = AsyncMock(return_value=RatingSnapshot(ratings, NOW))
    with patch.object(leaderboard_module, "BaseLayout"), \
            patch.object(leaderboard_module, "sort_bases", new=AsyncMock(return_value=rows)):
        asyncio.run(cog.base_leaderboard.callback.func(cog, ctx, "Golem Quarry", metric=metric))
    return screen(f"Base leaderboard by {metric}", "/base leaderboard district:Golem Quarry",
                  call=ctx.send.await_args, names=USERS)


def base_edit() -> dict:
    """`/base edit` lists each changed field as old → new."""
    stored = MagicMock(district="Golem Quarry", link=LINK, quality="Good", builder_id="400000000000000004",
                       expiration_date=NOW + 9 * 86400)
    stored.get_pymongo_collection.return_value.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
    cog = BaseCommands(MagicMock())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    builder = SimpleNamespace(id=400000000000000006, bot=False)
    with patch.object(manage_module, "BaseLayout", MagicMock(find_one=AsyncMock(return_value=stored))):
        asyncio.run(cog.base_edit.callback.func(cog, ctx, LINK, quality="Excellent", builder=builder,
                                                expired=True))
    return screen("Base edit, three fields changed", "/base edit", call=ctx.send.await_args, names=USERS)


def base_defense_log(sort: str = "oldest", *, page: int = 0, entries: int = 9, manager: bool = True) -> dict:
    builder, attacker = "400000000000000004", "400000000000000003"
    base = BaseLayout.model_construct(
        id="000000000000000000000001", district="Barbarian Camp", link=LINK, quality="Good",
        image_url=f"{ASSETS_URL}/unavailable.png", expiration_date=NOW + 12 * 86400, builder_id=builder,
        records=[[attacker, 2, 97, NOW - days * 86400] for days in range(entries, 0, -1)],
    )
    names = {builder: "**Ember**", attacker: "**Rook**"}
    rating = BaseRating(base.id, base.district, base.quality, builder, 1120 if sort == "elo_hi" else 945, 1)
    snapshot = RatingSnapshot({base.id: rating} if entries else {}, NOW)
    bot = _bot()
    bot.owner = SimpleNamespace(id=9999)
    cog = BaseCommands(bot)
    cog._base_ratings.load = AsyncMock(return_value=snapshot)
    ctx = MagicMock()
    ctx.author = SimpleNamespace(id=400000000000000004, has_any_role=lambda _roles: manager)
    state = BaseListState(base.district, 0, "Any", "Any", sort, 6)
    with patch.object(listing_module, "_base_names", new=AsyncMock(return_value=names)):
        payload = asyncio.run(cog._base_list_payload(ctx, base, state, defense_page=page, snapshot=snapshot))
    title = ("Barbarian Camp Base, performance and defenses" if manager
             else "Barbarian Camp Base (builder read-only view)")
    return screen(title, "/base view",
                  components=payload["components"], ephemeral=True, names=USERS)


def approval_receipt(*, failed_edit=False) -> dict:
    layout = ReviewLayout("000000000000000000000001", "Barbarian Camp", "Great", (), frozenset())
    row = Proposal(layout, "Good", 14, 2.60, 2.56, 2.19, 0.06, historical=True, pool_sizes=(44, 51))
    report = Review(None, 123, 32, (row,))
    token = "0123456789abcdef"
    cog = BaseCommands(MagicMock())
    cog._tier_reviews[token] = ReviewSession(1, NOW, report, displayed=(1, layout.id, LINK, 0))
    cog._base_ratings.review_scores = AsyncMock(return_value={})
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock(), edit_origin=AsyncMock(), responded=True)
    ctx.author.id = 1
    ctx.custom_id = f"tier_approve|{token}|1|0|{layout.id}"
    if failed_edit:
        ctx.edit_origin.side_effect = ipy.errors.HTTPException(MagicMock(status=503), {"message": "Unavailable"})
    with patch.object(review_module, "apply_review_action", return_value=replace(report, proposals=())):
        asyncio.run(cog.tier_review_approve.callback.func(cog, ctx))
    title = "Approval saved, card unavailable" if failed_edit else "Approval saved"
    return screen(title, "/base review · Approve", call=ctx.send.await_args)


def tier_review(category: int | None = None) -> dict:
    layout = ReviewLayout("000000000000000000000001", "Barbarian Camp", "Great", (), frozenset(), entries=14)
    rows = (
        Proposal(layout, "Excellent", 9, 1.78, 1.82, 2.20, 0.11, consistent=9, pool_sizes=(44, 24)),
        Proposal(layout, "Good", 14, 2.60, 2.56, 2.19, 0.06, historical=True, pool_sizes=(44, 51)),
        Proposal(layout, "Good", 10, 2.55, 2.48, 2.19, 0.03, pool_sizes=(44, 51),
                 blocked="An ongoing match needs this base to fill an open slot."),
        Proposal(replace(layout, declined_target="Good"), "Good", 12, 2.63, 2.57, 2.19, 0.08,
                 consistent=12, pool_sizes=(44, 51)),
    )
    reviewer = SimpleNamespace(id="400000000000000005", display_name=USERS["400000000000000005"])
    move = ApprovedMove(layout, "Good", reviewer.id, NOW - 3600, pool_sizes=(44, 51))
    report = Review(None, 123, 32, rows, historical=65, approved=(move,))
    session = ReviewSession(1, NOW + 900, report, district="Barbarian Camp",
                            scores={layout.id: 1248 if category == 0 else 1032})
    base = BaseLayout.model_construct(id=layout.id, district=layout.district, quality=layout.quality,
                                      declined_by=reviewer.id, declined_at=NOW - 1800,
                                      link=LINK, builder_id="400000000000000004", image_url=f"{ASSETS_URL}/unavailable.png")
    builder = SimpleNamespace(id=base.builder_id, display_name=USERS[base.builder_id])
    if category is None:
        title = "Tier review summary"
        components = review_components("0123456789abcdef", session)
    else:
        title = "Approved" if category == 4 else rows[category].category
        components = review_components("0123456789abcdef", session, category, base=base, builder=builder,
                                       reviewer=reviewer)
    return screen(title, "/base review", components=components, ephemeral=True, names=USERS)


def fingerprint_extract_refusal() -> dict:
    """`batch_size` belongs to the every-base run, so it is refused with one base."""
    cog = BaseCommands(MagicMock())
    ctx = MagicMock(defer=AsyncMock(), send=AsyncMock())
    asyncio.run(cog.base_fingerprint_extract.callback.func(cog, ctx, LINK, 4))
    return screen("Fingerprint extract, batch size with one base", "/base fingerprint extract",
                  call=ctx.send.await_args)


SCREENS = {
    "base_leaderboard": base_leaderboard,
    "base_leaderboard_elo": lambda: base_leaderboard("Elo"),
    "base_edit": base_edit,
    "base_defense_log": base_defense_log,
    "base_view_builder": lambda: base_defense_log(manager=False),
    "base_older_defenses": lambda: base_defense_log(page=1),
    "base_no_defenses": lambda: base_defense_log(entries=0),
    "base_highest_elo": lambda: base_defense_log("elo_hi"),
    "base_lowest_elo": lambda: base_defense_log("elo_lo"),
    "base_tier_review": tier_review,
    "base_tier_detail": lambda: tier_review(0),
    "base_tier_history": lambda: tier_review(1),
    "base_tier_blocked": lambda: tier_review(2),
    "base_tier_declined": lambda: tier_review(3),
    "base_tier_approved": lambda: tier_review(4),
    "base_approval_receipt": approval_receipt,
    "base_approval_refresh_failed": lambda: approval_receipt(failed_edit=True),
    "fingerprint_extract_refusal": fingerprint_extract_refusal,
}
