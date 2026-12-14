import re
import secrets
from dataclasses import replace
from time import monotonic, time

import interactions as ipy
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.game import DISTRICT_CHOICES
from elo_bot.config.ids import LVL1_ROLES
from elo_bot.core.base_review import ReviewEntry
from elo_bot.core.finals import FinalError
from elo_bot.discord.interactions import payload_roles, reply_privately
from elo_bot.discord.members import member_guild
from elo_bot.discord.mentions import fetch_members
from elo_bot.discord.pagination import InvalidPageError, build_page_jump_modal, parse_page_number
from elo_bot.extensions.base import groups
from elo_bot.features.bases.layouts.list_view import BaseListState
from elo_bot.features.bases.layouts.queries import DEFAULT_BASE_LIST_SORT, locate_base, visible_bases
from elo_bot.features.bases.layouts.review import ReviewAction, apply_review_action, load_review
from elo_bot.features.bases.layouts.review_ui import SUMMARY, ReviewSession, decision_actor, review_components
from elo_bot.features.seasons.selection import InvalidSeasonSelectionError


def _can_review(ctx: ipy.ComponentContext | ipy.ModalContext, session: ReviewSession) -> bool:
    roles = payload_roles(ctx)
    return (session.owner == int(ctx.author.id) and ctx.author.has_any_role(LVL1_ROLES)
            and (roles is None or not roles.isdisjoint(LVL1_ROLES)))


class BaseReviewCommands:
    base = groups.base

    @base.subcommand(sub_cmd_name="review", sub_cmd_description="Review, approve or decline suggested base tier changes")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(name="district", description="Filter by district", opt_type=ipy.OptionType.STRING,
                      choices=DISTRICT_CHOICES)
    @ipy.slash_option(name="quality", description="Filter by the tier before the move", opt_type=ipy.OptionType.STRING,
                      choices=groups.BASE_QUALITY_CHOICES)
    @ipy.slash_option(name="season", description="Limit dated results to the end of a past season (default: all time)",
                      opt_type=ipy.OptionType.INTEGER, min_value=1)
    @ipy.slash_option(name="direction", description="Show promotions or demotions", opt_type=ipy.OptionType.STRING,
                      choices=[ipy.SlashCommandChoice(name=value, value=value) for value in ("Promotions", "Demotions")])
    async def base_review(self, ctx: ipy.SlashContext, district: str | None = None, quality: str | None = None,
                          season: int | None = None, direction: str | None = None) -> None:
        await ctx.defer(ephemeral=True)
        try:
            report = await load_review(season, district, quality, direction)
        except InvalidSeasonSelectionError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        scores = await self._base_ratings.review_scores(report)
        session = ReviewSession(int(ctx.author.id), monotonic() + 900, report, district, quality, direction,
                                scores=scores)
        token = secrets.token_hex(8)
        self._tier_reviews = {k: v for k, v in self._tier_reviews.items() if v.expires > monotonic()}
        if report.entries:
            self._tier_reviews[token] = session
        await ctx.send(components=review_components(token, session), ephemeral=True,
                       allowed_mentions=ipy.AllowedMentions.none())

    @ipy.component_callback(re.compile(r"^tier_category\|[a-f0-9]{16}$"))
    async def tier_review_category(self, ctx: ipy.ComponentContext) -> None:
        if len(ctx.values) != 1 or ctx.values[0] not in {str(i) for i in range(SUMMARY + 1)}:
            await ctx.send(f"{ERROR_EMOJI} This page no longer exists.", ephemeral=True)
            return
        await self._navigate_review(ctx, selection=int(ctx.values[0]))

    @ipy.component_callback(re.compile(r"^tier_review\|[a-f0-9]{16}\|[0-4]\|(?:jump|\d+\|(?:prev|next|log))$"))
    async def tier_review_page(self, ctx: ipy.ComponentContext) -> None:
        await self._navigate_review(ctx)

    @ipy.modal_callback(re.compile(r"^tier_review_modal\|[a-f0-9]{16}\|[0-4]\|jump$"))
    async def tier_review_modal(self, ctx: ipy.ModalContext, **response) -> None:
        await self._navigate_review(ctx, page_number=response.get("page", ""))

    @ipy.component_callback(re.compile(r"^tier_approve\|[a-f0-9]{16}\|[01]\|\d+\|[a-f0-9]{24}$"))
    async def tier_review_approve(self, ctx: ipy.ComponentContext) -> None:
        await self._navigate_review(ctx, action="approve")

    @ipy.component_callback(re.compile(r"^tier_(?:decline|restore|undo)\|[a-f0-9]{16}\|[0134]\|\d+\|[a-f0-9]{24}$"))
    async def tier_review_decision(self, ctx: ipy.ComponentContext) -> None:
        action = ctx.custom_id.partition("|")[0].removeprefix("tier_")
        await self._navigate_review(ctx, action=action)

    async def _navigate_review(
            self, ctx: ipy.ComponentContext | ipy.ModalContext, *, selection: int | None = None,
            page_number: str | None = None, action: ReviewAction | None = None,
    ) -> None:
        if ctx.message is None:
            await ctx.send(f"{ERROR_EMOJI} The paginated message is no longer available.", ephemeral=True)
            return
        _, token, *parts = ctx.custom_id.split("|")
        session = self._tier_reviews.get(token)
        if not session or session.expires <= monotonic():
            self._tier_reviews.pop(token, None)
            await ctx.send(f"{ERROR_EMOJI} This review expired. Run `/base review` again.", ephemeral=True)
            return
        if not _can_review(ctx, session):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!", ephemeral=True)
            return
        category = selection if selection is not None else int(parts[0])
        rows = session.rows(category)
        if selection is None and parts[1] == "jump" and page_number is None:
            await ctx.send_modal(build_page_jump_modal(f"tier_review_modal|{token}|{category}|jump"))
            return
        if page_number is None:
            index = 0 if selection is not None else int(parts[1])
        else:
            try:
                index = parse_page_number(page_number, len(rows)) - 1
            except InvalidPageError as error:
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        if category != SUMMARY and index >= len(rows):
            await ctx.send(f"{ERROR_EMOJI} This page no longer exists.", ephemeral=True)
            return
        if ctx.custom_id.endswith("|log"):
            await self._review_defenses(ctx, rows[index])
            return
        await ctx.defer(edit_origin=True)
        async with session.lock:
            if self._tier_reviews.get(token) is not session or session.expires <= monotonic() or not _can_review(ctx, session):
                await reply_privately(ctx, f"{ERROR_EMOJI} This review changed. Use the latest controls.")
                return
            notice = ""
            if action:
                item = rows[index]
                shown = session.displayed
                if not shown or shown[:2] != (category, item.layout.id) or parts[2] != item.layout.id:
                    await reply_privately(ctx, f"{ERROR_EMOJI} This suggestion is no longer available.")
                    return
                try:
                    updated = await apply_review_action(
                        session.report, item, action, actor=str(session.owner), token=token,
                        link=shown[2], image_revision=shown[3], expires=session.expires,
                        district=session.district, quality=session.quality, direction=session.direction,
                    )
                except (PyMongoError, FinalError):
                    command = "/base view" if action in ("approve", "undo") else "/base review"
                    await reply_privately(ctx, f"{ERROR_EMOJI} Could not verify the change. Check `{command}`.")
                    return
                if updated is None:
                    await reply_privately(ctx, f"{ERROR_EMOJI} This suggestion changed or is no longer available. "
                                          "Run `/base review` again.")
                    return
                outcome = {"approve": "approved", "decline": "declined", "restore": "restored", "undo": "reverted"}[action]
                notice = f"{SUCCESS_EMOJI} {item.layout.district} · **{item.layout.quality} → {item.target}** {outcome}."
                self._tier_reviews.pop(token, None)
                scores = await self._base_ratings.review_scores(updated)
                session = replace(session, report=updated, displayed=None, scores=scores)
                token = secrets.token_hex(8)
                remaining = session.rows(category)
                category, index = (category, min(index, len(remaining) - 1)) if remaining else (SUMMARY, 0)
            try:
                await self._show_review(ctx, token, session, category, index,
                                        notice if action != "approve" else "", completed=bool(action))
            except (ipy.errors.HTTPException, PyMongoError):
                if not notice:
                    raise
                await reply_privately(ctx, f"{notice} Run `/base review` to refresh the list.")
            else:
                if action == "approve":
                    await reply_privately(ctx, notice)

    async def _show_review(
            self, ctx: ipy.ComponentContext | ipy.ModalContext, token: str, session: ReviewSession,
            category: int, index: int, notice: str, *, completed: bool,
    ) -> None:
        base = None
        builder = None
        reviewer = None
        if category != SUMMARY:
            row = session.rows(category)[index]
            layout = row.layout
            query = await visible_bases(self.bot, ctx.author, layout.district, layout.quality)
            base = await query.find({
                "_id": PydanticObjectId(layout.id), "expiration_date": {"$gt": time()},
                f"tier_history.{layout.tier_revision}": {"$exists": False},
            }).first_or_none()
            if base and session.report.season is None and base.review_revision != layout.review_revision:
                base = None
            if base:
                actor = decision_actor(row, base)
                ids = {uid for uid in (base.builder_id, actor) if uid}
                if ids:
                    members = await fetch_members(await member_guild(ctx), ids)
                    builder = members.get(base.builder_id)
                    reviewer = members.get(actor)
        components = review_components(token, session, category, index, base, notice,
                                       completed=completed, builder=builder, reviewer=reviewer)
        if isinstance(ctx, ipy.ModalContext):
            await ctx.edit("@original", components=components, allowed_mentions=ipy.AllowedMentions.none())
        else:
            await ctx.edit_origin(components=components, allowed_mentions=ipy.AllowedMentions.none())
        if session.report.entries:
            displayed = (category, str(base.id), base.link, base.image_revision) if base else None
            self._tier_reviews[token] = replace(session, displayed=displayed)

    async def _review_defenses(self, ctx: ipy.ComponentContext, item: ReviewEntry) -> None:
        await ctx.defer(ephemeral=True)
        query = await visible_bases(self.bot, ctx.author, item.layout.district, item.layout.quality)
        base, position, total = await locate_base(query, item.layout.id, DEFAULT_BASE_LIST_SORT)
        if not base or base.expiration_date <= time():
            await ctx.send(f"{ERROR_EMOJI} This base is unavailable. Run `/base review` again.", ephemeral=True)
            return
        state = BaseListState(base.district, position, "Defense Log", base.quality, "Any",
                              DEFAULT_BASE_LIST_SORT, total)
        await ctx.send(ephemeral=True, **await self._base_list_payload(ctx, base, state))
