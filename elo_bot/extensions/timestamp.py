import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

import interactions as ipy
from anyio import fail_after
from pymongo.errors import ConnectionFailure

from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.core.timestamp_dates import TimestampInputError
from elo_bot.core.timestamps import Candidate
from elo_bot.db.timestamp_models import TimestampDraft
from elo_bot.features.timestamps.conversion import (
    CONVERT_MODAL, CONVERT_PICK, CONVERT_POST, CONVERT_ZONE, TimeConversion, conversion_content, conversion_controls,
    convert_times,
)
from elo_bot.features.timestamps.drafts import consume_draft, get_draft, remember_zone, saved_zone
from elo_bot.features.timestamps.publishing import TimestampPublicationError, publish_conversion, publish_timestamp
from elo_bot.features.timestamps.ui import candidate_prompt, submitted_candidates, timestamp_choices
from elo_bot.features.timestamps.zones import TimeZone, find_zones, load_zone, pick_zone, zone_for_input


type TimestampContext = ipy.SlashContext | ipy.ContextMenuContext | ipy.ComponentContext | ipy.ModalContext
_DRAFT_TTL: Final = timedelta(minutes=15)
_AUTOCOMPLETE_LOOKUP_SECONDS: Final = 0.75
_EXPIRED: Final = "This timestamp selection expired. Run `/timestamp` again."
_FIRST_USE: Final = (
    "Select a time zone in `timezone` the first time you use `/timestamp`.\n\n"
    "I’ll remember your choice. To change it, select a different one the next time you run the command."
)
_NO_TIMES: Final = "I couldn’t find a time in this message. I look for times such as `21:00`, `9pm`, or `21 UTC`."
_AUTHOR_ZONE: Final = "the author’s saved time zone"
_CONVERSION_TARGET: Final = r"[0-9]{1,20}\|[0-9]{1,20}"
# Previews whose Post is running or done, so a double click cannot publish the same times twice.
_posted_previews: set[int] = set()

@dataclass(frozen=True, slots=True)
class TimestampRequest:
    expression: str
    anchor: datetime
    zone: TimeZone


class TimestampCommands(ipy.Extension):
    @ipy.slash_command(name="timestamp", description="Post a Discord timestamp from a date or time")
    @ipy.slash_option(name="when", description="When it is, such as in two hours or Thursday at 19:00",
                      opt_type=ipy.OptionType.STRING, required=True, autocomplete=True, max_length=100)
    @ipy.slash_option(name="timezone", description="Time zone, country, city, or UTC offset",
                      opt_type=ipy.OptionType.STRING, autocomplete=True, max_length=100)
    async def timestamp(self, ctx: ipy.SlashContext, when: str, timezone: str | None = None) -> None:
        await ctx.defer(ephemeral=True)
        owner = int(ctx.author.id)
        if timezone is None:
            zone = await saved_zone(owner)
            if zone is None:
                await ctx.send(f"{ERROR_EMOJI} {_FIRST_USE}", ephemeral=True)
                return
        else:
            selection = pick_zone(timezone)
            if selection is None:
                await ctx.send(f"{ERROR_EMOJI} Choose a time zone from the `timezone` suggestions.",
                               ephemeral=True)
                return
            zone = selection.key
            await remember_zone(owner, zone)

        request = TimestampRequest(when, ctx.id.created_at, load_zone(zone))
        try:
            candidates = submitted_candidates(request.expression, request.anchor, request.zone, prefer_next=True)
        except TimestampInputError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        await self._deliver(ctx, request, candidates)

    @timestamp.autocomplete("timezone")
    async def timezone_autocomplete(self, ctx: ipy.AutocompleteContext) -> None:
        await ctx.send([ipy.SlashCommandChoice(name=zone.label, value=zone.key)
                        for zone in find_zones(ctx.input_text)[:25]])

    @timestamp.autocomplete("when")
    async def when_autocomplete(self, ctx: ipy.AutocompleteContext) -> None:
        text = ctx.input_text
        timezone = ctx.kwargs.get("timezone")
        if isinstance(timezone, str) and timezone:
            selection = pick_zone(timezone)
            zone = selection.key if selection else None
        else:
            try:
                with fail_after(_AUTOCOMPLETE_LOOKUP_SECONDS):
                    zone = await saved_zone(int(ctx.author_id))
            except (TimeoutError, ConnectionFailure):
                await ctx.send([ipy.SlashCommandChoice(name="Time zone lookup unavailable · Select a time zone",
                                                        value=text or "in two hours")])
                return
        choices = timestamp_choices(text, ctx.id.created_at, load_zone(zone) if zone else None)
        if not choices:
            hint = "Try 19:00, tmrw at 19:00, or in 2 hours" if zone else "Select a time zone to see dates and times"
            choices = [ipy.SlashCommandChoice(name=hint, value=text or "in two hours")]
        await ctx.send(choices)

    @staticmethod
    async def _reply(ctx: TimestampContext, content: str, *controls: ipy.Button | ipy.StringSelectMenu) -> None:
        components = list(controls)
        if isinstance(ctx, ipy.ComponentContext):
            await ctx.edit_origin(content=content, components=components)
        else:
            await ctx.send(content, components=components, ephemeral=True)

    async def _post(self, ctx: TimestampContext, candidate: datetime) -> None:
        try:
            await publish_timestamp(ctx, candidate)
        except TimestampPublicationError as error:
            await self._reply(ctx, f"{ERROR_EMOJI} {error}")
            return
        if isinstance(ctx, ipy.SlashContext):
            with suppress(ipy.errors.NotFound):
                await ctx.delete()
        else:
            await self._reply(ctx, f"{SUCCESS_EMOJI} Timestamp posted.")

    async def _deliver(self, ctx: TimestampContext, request: TimestampRequest, candidates: tuple[Candidate, ...]) -> None:
        if len(candidates) == 1 and isinstance(candidates[0], datetime):
            await self._post(ctx, candidates[0])
            return
        draft = await TimestampDraft(id=int(ctx.id), owner_id=int(ctx.author.id), channel_id=int(ctx.channel_id),
                                     expression=request.expression, anchor=int(request.anchor.timestamp()),
                                     zone=str(request.zone), expires_at=datetime.now(UTC) + _DRAFT_TTL).insert()
        content, control = candidate_prompt(draft, candidates)
        await self._reply(ctx, content, control)

    async def _selected(self, ctx: ipy.ComponentContext | ipy.ModalContext,
                        index_text: str) -> tuple[TimestampDraft, Candidate] | None:
        _, draft_id, owner, *_ = ctx.custom_id.split("|")
        if int(owner) != ctx.author.id:
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return None
        draft = await get_draft(int(draft_id), int(owner), int(ctx.channel_id))
        if draft is None:
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return None
        try:
            candidates = submitted_candidates(draft.expression, datetime.fromtimestamp(draft.anchor, UTC),
                                             load_zone(draft.zone))
        except TimestampInputError:
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return None
        if not index_text.isascii() or not index_text.isdecimal() or len(index_text) > 2:
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return None
        index = int(index_text)
        if index >= len(candidates):
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return None
        return draft, candidates[index]

    async def _claim(self, ctx: ipy.ComponentContext | ipy.ModalContext, draft: TimestampDraft) -> bool:
        if not await consume_draft(draft):
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return False
        await ctx.defer(edit_origin=True)
        return True

    @ipy.component_callback(re.compile(r"^timestamp_choose\|[0-9]{1,20}\|[0-9]{1,20}$"))
    async def choose_timestamp(self, ctx: ipy.ComponentContext) -> None:
        index = ctx.values[0] if ctx.values else "0"
        result = await self._selected(ctx, index)
        if result is None:
            return
        draft, candidate = result
        if isinstance(candidate, datetime):
            if await self._claim(ctx, draft):
                await self._post(ctx, candidate)
            return
        await ctx.send_modal(ipy.Modal(
            ipy.ShortText(label="Time", custom_id="clock", placeholder="19:00 or 7pm", required=True, max_length=20),
            title="Choose a time", custom_id=f"timestamp_time|{draft.id}|{draft.owner_id}|{index}",
        ))

    @ipy.modal_callback(re.compile(r"^timestamp_time\|[0-9]{1,20}\|[0-9]{1,20}\|[0-9]{1,2}$"))
    async def enter_clock(self, ctx: ipy.ModalContext, clock: str) -> None:
        result = await self._selected(ctx, ctx.custom_id.rsplit("|", 1)[-1])
        if result is None:
            return
        draft, candidate = result
        if isinstance(candidate, datetime):
            await ctx.send(f"{ERROR_EMOJI} {_EXPIRED}", ephemeral=True)
            return
        request = TimestampRequest(f"{candidate.isoformat()} at {clock}",
                                   datetime.fromtimestamp(draft.anchor, UTC), load_zone(draft.zone))
        try:
            candidates = submitted_candidates(request.expression, request.anchor, request.zone)
        except TimestampInputError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        if await self._claim(ctx, draft):
            await self._deliver(ctx, request, candidates)

    @ipy.message_context_menu(name="Convert Times", contexts=[ipy.ContextType.GUILD])
    async def convert_times_menu(self, ctx: ipy.ContextMenuContext) -> None:
        await ctx.defer(ephemeral=True)
        await self._show_conversion(ctx, ctx.target, "")

    @staticmethod
    async def _conversion(message: ipy.Message, zone_key: str) -> tuple[TimeConversion, str]:
        """An empty `zone_key` reads times without a written zone in the author's saved zone."""
        if zone_key:
            fallback, label = load_zone(zone_key), f"`{zone_key}`"
        else:
            saved = await saved_zone(int(message.author.id))
            fallback, label = load_zone(saved) if saved else None, _AUTHOR_ZONE
        conversion = convert_times(message.content or "", ipy.Snowflake(message.id).created_at, fallback)
        return conversion, conversion_content(conversion, label)

    async def _show_conversion(self, ctx: TimestampContext, message: ipy.Message, zone_key: str) -> None:
        conversion, content = await self._conversion(message, zone_key)
        await self._present_conversion(ctx, message, zone_key, conversion, content)

    async def _present_conversion(self, ctx: TimestampContext, message: ipy.Message, zone_key: str,
                                  conversion: TimeConversion, content: str) -> None:
        if not conversion.lines:
            await self._reply(ctx, f"{ERROR_EMOJI} {_NO_TIMES}")
            return
        own_zone = await saved_zone(int(ctx.author.id)) if conversion.needs_zone else None
        await self._reply(ctx, content, *conversion_controls(int(message.id), int(ctx.author.id), conversion,
                                                             zone_key, own_zone))

    @staticmethod
    async def _owns_conversion(ctx: ipy.ComponentContext | ipy.ModalContext, owner: str) -> bool:
        if int(owner) == ctx.author.id:
            return True
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
        return False

    async def _conversion_target(self, ctx: ipy.ComponentContext | ipy.ModalContext,
                                 message_id: str) -> ipy.Message | None:
        channel = ctx.channel or await ctx.client.fetch_channel(ctx.channel_id)
        try:
            message = await channel.fetch_message(int(message_id))
        except ipy.errors.Forbidden:
            await self._reply(ctx, f"{ERROR_EMOJI} I can’t read that message. Check my permissions.")
            return None
        if message is None:
            await self._reply(ctx, f"{ERROR_EMOJI} The message is no longer available.")
        return message

    @ipy.component_callback(re.compile(rf"^{CONVERT_ZONE}\|{_CONVERSION_TARGET}\|[^|]{{1,40}}$"))
    async def use_conversion_zone(self, ctx: ipy.ComponentContext) -> None:
        _, message_id, owner, zone_key = ctx.custom_id.split("|")
        if not await self._owns_conversion(ctx, owner):
            return
        await ctx.defer(edit_origin=True)
        if message := await self._conversion_target(ctx, message_id):
            await self._show_conversion(ctx, message, zone_key)

    @ipy.component_callback(re.compile(rf"^{CONVERT_PICK}\|{_CONVERSION_TARGET}$"))
    async def pick_conversion_zone(self, ctx: ipy.ComponentContext) -> None:
        _, message_id, owner = ctx.custom_id.split("|")
        if not await self._owns_conversion(ctx, owner):
            return
        await ctx.send_modal(ipy.Modal(
            ipy.ShortText(label="Time zone", custom_id="zone", placeholder="London, Europe/Berlin, or UTC+2",
                          required=True, max_length=100),
            title="Choose a time zone", custom_id=f"{CONVERT_MODAL}|{message_id}|{owner}",
        ))

    @ipy.modal_callback(re.compile(rf"^{CONVERT_MODAL}\|{_CONVERSION_TARGET}$"))
    async def enter_conversion_zone(self, ctx: ipy.ModalContext, zone: str) -> None:
        _, message_id, owner = ctx.custom_id.split("|")
        if not await self._owns_conversion(ctx, owner):
            return
        zone_key = zone_for_input(zone)
        if zone_key is None:
            await ctx.send(f"{ERROR_EMOJI} Enter one time zone, such as `London`, `Europe/Berlin`, or `UTC+2`.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        if (message := await self._conversion_target(ctx, message_id)) is None:
            return
        if int(message.author.id) == int(owner):
            await remember_zone(int(owner), zone_key)
        await self._show_conversion(ctx, message, zone_key)

    @ipy.component_callback(re.compile(rf"^{CONVERT_POST}\|{_CONVERSION_TARGET}\|[^|]{{0,40}}$"))
    async def post_conversion(self, ctx: ipy.ComponentContext) -> None:
        _, message_id, owner, zone_key = ctx.custom_id.split("|")
        if not await self._owns_conversion(ctx, owner):
            return
        preview_id = int(ctx.message_id)
        if preview_id in _posted_previews:
            await ctx.send(f"{ERROR_EMOJI} These times are already being posted.", ephemeral=True)
            return
        _posted_previews.add(preview_id)
        posted = False
        try:
            await ctx.defer(edit_origin=True)
            if (message := await self._conversion_target(ctx, message_id)) is None:
                return
            conversion, content = await self._conversion(message, zone_key)
            preview = ctx.message
            if not conversion.has_times or conversion.needs_zone or preview is None or preview.content != content:
                # The message or the author's zone changed since the preview; show what Post would publish now.
                await self._present_conversion(ctx, message, zone_key, conversion, content)
                return
            try:
                await publish_conversion(ctx, message, content)
            except TimestampPublicationError as error:
                await self._reply(ctx, f"{ERROR_EMOJI} {error}")
                return
            posted = True
            await self._reply(ctx, f"{SUCCESS_EMOJI} Times posted.")
        finally:
            if not posted:
                _posted_previews.discard(preview_id)
