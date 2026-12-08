from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from functools import partial
import logging
from typing import Final

import anyio
import interactions as ipy
from beanie import PydanticObjectId
from pydantic import JsonValue
from pymongo.errors import PyMongoError

from elo_bot.config.emojis import WATCH_EMOJI
from elo_bot.config.ids import FINAL_CHANNEL, FINAL_NOTIFICATION_ROLE
from elo_bot.config.presentation import RED_COLOR
from elo_bot.discord.embeds import embed_color, embed_edit_payload
from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.core.finals import NODE_IDS, is_final_match
from elo_bot.db import EloFinal, Match
from elo_bot.db.publication_models import MatchMessagePublication
from elo_bot.features.finals.embeds import final_season_label


_PUBLICATION_PLACEHOLDERS: Final = frozenset(("Updating…", "Updating...", "Loading…", "Loading..."))
_LIVE_SPECTATE_PREFIX: Final = "live_spectate|"
FINAL_MATCH_PING: Final = f"<@&{FINAL_NOTIFICATION_ROLE}>"
SCHEDULED_MATCH_TITLES: Final = frozenset(("**Match Scheduled**", "**Match Rescheduled**"))


def final_match_content_edit(message: ipy.Message) -> dict[str, JsonValue]:
    if message.content == FINAL_MATCH_PING:
        return {}
    return {"content": FINAL_MATCH_PING, "allowed_mentions": {"parse": []}}


def match_title_parts(title: str | None) -> tuple[str | None, str | None]:
    if title:
        prefix, separator, status = title.partition(" · ")
        code = prefix.removeprefix("**")
        if separator and code in NODE_IDS:
            return code, f"**{status}"
    return None, title


def match_title(status: str, code: str | None) -> str:
    return f"**{code} · {status.removeprefix('**')}" if code else status


SUBMIT_BASES_HINT = ("If you wish to submit your own bases instead of using helpers' bases, "
                     "please click on the \"Submit Bases\" button!")


def match_message_embeds(embeds: Sequence[ipy.Embed]) -> list[ipy.Embed | dict[str, JsonValue]]:
    """Clear legacy publication placeholders when editing committed match messages."""
    result: list[ipy.Embed | dict[str, JsonValue]] = []
    for embed in embeds:
        if embed.description in _PUBLICATION_PLACEHOLDERS:
            payload = embed_edit_payload(embed)
            payloads = payload if isinstance(payload, list) else [payload]
            for item in payloads:
                item["description"] = ""
            result.extend(payloads)
        else:
            result.append(embed)
    return result


def reason_description(reason: str | None) -> str | None:
    """A Final correction's or forfeit's reason, shown as the description of the match's ended embeds."""
    return f"**Reason:** {reason}" if reason else None


def _is_live_spectate(component: ipy.BaseComponent) -> bool:
    return str(getattr(component, "custom_id", "") or "").startswith(_LIVE_SPECTATE_PREFIX)


def _is_link(component: ipy.BaseComponent) -> bool:
    return getattr(component, "style", None) == ipy.ButtonStyle.LINK


def link_rows(components: Sequence[ipy.BaseComponent]) -> list[ipy.ActionRow]:
    """A message's link buttons. They open a page rather than act on the match, so clearing controls keeps them."""
    return [ipy.ActionRow(*links) for row in components if isinstance(row, ipy.ActionRow)
            if (links := [component for component in row.components if _is_link(component)])]


def has_match_controls(components: Sequence[ipy.BaseComponent]) -> bool:
    return any(not _is_link(component) for row in components for component in getattr(row, "components", (row,)))


def with_watch_button(components: Sequence[ipy.BaseComponent], url: str | None) -> list[ipy.BaseComponent]:
    """The controls with the Watch button for ``url`` (replacing an older one), or without it for None."""
    rows: list[ipy.BaseComponent] = []
    for row in components:
        if not isinstance(row, ipy.ActionRow):
            rows.append(row)
        elif kept := [component for component in row.components if not _is_link(component)]:
            rows.append(ipy.ActionRow(*kept))
    if url:
        watch = ipy.Button(style=ipy.ButtonStyle.LINK, label="Watch", emoji=WATCH_EMOJI, url=url)
        row = next((row for row in rows if isinstance(row, ipy.ActionRow) and len(row.components) < 5
                    and all(isinstance(component, ipy.Button) for component in row.components)), None)
        if row is None:
            rows.append(ipy.ActionRow(watch))
        else:
            row.components.append(watch)
    return rows


async def mark_match_message_ended(message: ipy.Message, *, clear_controls: bool = False,
                                   description: str | None = None, require_confirmation: bool = False) -> None:
    """Mark a match message ended; a live match has nothing left to spectate, so its Spectate always goes.

    A war side keeps its controls (``clear_controls=False``): its scores can still be corrected, and its clan can
    still be spectated, since the war Spectate click decides who may be invited.
    ``description``, when given, replaces the embed's description, e.g. with a Final result's reason.
    ``require_confirmation`` raises MessageEditUnconfirmed when Discord returns no edited message.
    """
    if not message.embeds:
        return
    code, status = match_title_parts(message.embeds[0].title)
    # Top-level components are usually action rows; other layout components hold no Spectate button.
    has_live_spectate = any(_is_live_spectate(component) for row in message.components
                            for component in getattr(row, "components", ()))
    if (status != "**Match Ended**"
            or message.embeds[0].color != RED_COLOR
            or any(embed.description in _PUBLICATION_PLACEHOLDERS for embed in message.embeds)
            or (description is not None and message.embeds[0].description != description)
            or (clear_controls and has_match_controls(message.components)) or has_live_spectate):
        embeds = deepcopy(message.embeds)
        embeds[0].title = match_title("**Match Ended**", code)
        embeds[0].color = RED_COLOR
        if description is not None:
            embeds[0].description = description
        edit = partial(edit_channel_message, message, require_confirmation=require_confirmation,
                       embeds=match_message_embeds(embeds))
        if clear_controls:
            await edit(components=link_rows(message.components))
        elif has_live_spectate:
            rows = []
            for row in message.components:
                if not isinstance(row, ipy.ActionRow):
                    rows.append(row)
                elif kept := [component for component in row.components if not _is_live_spectate(component)]:
                    rows.append(ipy.ActionRow(*kept))
            await edit(components=rows)
        else:
            await edit()


async def end_thread_match_messages(thread: ipy.GuildText | ipy.ThreadChannel, match: Match, *,
                                    description: str | None = None) -> None:
    """Mark a decided match's start messages in its thread ended; a war side keeps its controls."""
    for message_id in dict.fromkeys(filter(None, match.old_msgs)):
        try:
            message = await thread.fetch_message(int(message_id))
            if message is not None:
                await mark_match_message_ended(message, clear_controls=not match.is_war, description=description)
        except ipy.errors.NotFound:
            # A deleted message still in the cache fails only at the edit.
            continue


async def mark_match_message_aborted(message: ipy.Message, *, public: bool) -> None:
    """Retitle a match message Match Aborted and remove its controls, keeping link buttons such as Watch."""
    embeds = deepcopy(message.embeds) or [ipy.Embed()]
    code, _ = match_title_parts(embeds[0].title)
    embeds[0].title = match_title("**Match Aborted**", code)
    embeds[0].description = None
    if public:
        embeds[0].color = RED_COLOR
    await edit_channel_message(message, embeds=match_message_embeds(embeds), components=link_rows(message.components))


@dataclass(frozen=True, slots=True)
class MatchMessageState:
    match_id: PydanticObjectId
    player: int
    is_war: bool
    participants: tuple[str, ...]
    times: tuple[int | None, ...]
    hosts: tuple[str | None, ...]
    host_clans: tuple[str | None, ...]
    old_messages: tuple[int | None, ...]
    final_identity: tuple[str, str, int, int, bool, str | None] | None = None

    @classmethod
    def capture(cls, match: Match, player: int) -> "MatchMessageState":
        """Capture the committed run before any message preparation awaits."""
        assert match.id is not None
        return cls(
            match.id, player, match.is_war,
            tuple(participant.user_id for participant in match.participants),
            tuple(match.times), tuple(match.hosts), tuple(match.host_clans), tuple(match.old_msgs),
            (match.final_id, match.final_node_id, match.final_contestant_revision, match.final_attempt,
             match.final_superseded, match.final_result_id) if is_final_match(match) else None,
        )

    def binding_filter(self) -> Mapping[str, JsonValue | PydanticObjectId]:
        # The stored mode must be present: a row without `is_war` may also lack the side arrays the bound writes
        # index into, which a numeric-subfield write would turn into objects.
        query: dict[str, JsonValue | PydanticObjectId] = {"_id": self.match_id, "is_war": self.is_war}
        if self.final_identity:
            query.update(dict(zip(("final_id", "final_node_id", "final_contestant_revision", "final_attempt",
                                   "final_superseded", "final_result_id"), self.final_identity)))
        for player in (self.player,) if self.is_war else (0, 1):
            query.update({
                f"participants.{player}.user_id": self.participants[player],
                f"times.{player}": self.times[player],
                f"hosts.{player}": self.hosts[player],
                f"host_clans.{player}": self.host_clans[player],
                f"old_msgs.{player}": self.old_messages[player],
            })
        return query


class MatchMessagePublicationError(RuntimeError):
    def __init__(self, match_id: PydanticObjectId, player: int) -> None:
        self.match_id = match_id
        self.player = player
        super().__init__(f"Match {match_id} changed before side {player}'s message finished publishing")


async def _mark_incomplete(message: ipy.Message, embed: ipy.Embed, *, preserve_controls: bool = False) -> None:
    incomplete = deepcopy(embed)
    code, _ = match_title_parts(embed.title)
    incomplete.title = match_title("**Match Update Incomplete**", code)
    incomplete.description = "This match message could not be finalized. Ask a staff member to check the match status."
    try:
        if preserve_controls:
            await edit_channel_message(message, embed=incomplete)
        else:
            await edit_channel_message(message, embed=incomplete, components=[])
    except ipy.errors.HTTPException:
        logging.exception("Unable to mark match message %s incomplete", message.id)


async def _publish_match_message(
        ctx: ipy.InteractionContext,
        match: Match,
        expected: MatchMessageState,
        *,
        embed: ipy.Embed,
        content: str | None = None,
        components: Sequence[ipy.ActionRow] | None = None,
        existing_message: ipy.Message | None = None,
        replace_thread_controls: bool = False,
        public_channel: ipy.GuildText | None = None,
) -> ipy.Message:
    """Persist the exact final payload before publishing a new or existing match message."""
    embed = deepcopy(embed)
    if embed.description in _PUBLICATION_PLACEHOLDERS:
        embed.description = ""
    code, status = match_title_parts(embed.title)
    if status in SCHEDULED_MATCH_TITLES:
        embed.color = embed_color()
    public = public_channel is not None
    public_final = public and is_final_match(match)
    bracket_reply = None
    if public_final and match.final_id:
        final = await EloFinal.get(PydanticObjectId(match.final_id))
        if final and final.bracket_message_id:
            # A new Final announcement replies to the bracket; it still sends if the bracket was deleted.
            bracket_reply = ipy.MessageReference(message_id=int(final.bracket_message_id), fail_if_not_exists=False)
        embed.set_author(name=final_season_label(final.season_number) if final else "Elo Final")
        code = match.final_node_id
        if status:
            embed.title = match_title(status, code)
    replace_controls = components is not None and (public or replace_thread_controls)
    channel = public_channel if public else ctx.channel
    final_role = FINAL_MATCH_PING if public_final and channel.id == FINAL_CHANNEL else None
    old_message_id = match.msg if public else expected.old_messages[expected.player]
    field = "msg" if public else f"old_msgs.{expected.player}"
    publication_field = "public_message_publication" if public else f"message_publications.{expected.player}"
    query = dict(expected.binding_filter())
    if public:
        query[field] = old_message_id
    pending = deepcopy(embed)
    pending.title = match_title("**Match**", code)
    pending.description = "Updating…"
    message = existing_message
    if message is None:
        with anyio.CancelScope(shield=True):
            if final_role:
                message = await channel.send(final_role, embed=pending, components=[],
                    allowed_mentions=ipy.AllowedMentions(roles=[FINAL_NOTIFICATION_ROLE]),
                    nonce=f"f{match.id}", enforce_nonce=True, reply_to=bracket_reply)
            else:
                message = await channel.send(content, embed=pending, components=[], reply_to=bracket_reply)
    else:
        if (str(message.id) != str(old_message_id)
                or int(message._channel_id) != int(public_channel.id if public else ctx.channel_id)):
            raise MatchMessagePublicationError(expected.match_id, expected.player)
        if not replace_controls:
            components = message.components
    components = components or ()
    if public_final and match.stream_url and (existing_message is None or replace_controls):
        components = with_watch_button(components, match.stream_url)
    final_embeds = embed_edit_payload(embed)
    publication = MatchMessagePublication(
        pending=True, message_id=int(message.id), is_war=expected.is_war, participants=expected.participants,
        times=expected.times, hosts=expected.hosts, host_clans=expected.host_clans,
        embeds=final_embeds if isinstance(final_embeds, list) else [final_embeds],
        components=[row.to_dict() for row in components],
    )
    publication_payload = publication.model_dump(mode="json", exclude_defaults=True)
    collection = match.get_pymongo_collection()
    message_id = str(message.id) if public else int(message.id)

    def remember_publication(value: MatchMessagePublication) -> None:
        if public:
            match.msg = str(message.id)
            match.public_message_publication = value
        else:
            match.old_msgs[expected.player] = int(message.id)
            match.message_publications[expected.player] = value
        saved_state = match.get_saved_state()
        if saved_state is not None:
            if public:
                saved_state["msg"] = str(message.id)
                saved_state["public_message_publication"] = value.model_dump(mode="json")
            else:
                saved_state["old_msgs"][expected.player] = int(message.id)
                saved_state.setdefault("message_publications", [None, None])[expected.player] = value.model_dump(mode="json")

    try:
        if not public:
            await collection.update_one(
                {"_id": expected.match_id, "message_publications": {"$exists": False}},
                {"$set": {"message_publications": [None, None]}},
            )
            match.model_fields_set.add("message_publications")
        result = await collection.update_one(query, {"$set": {
            field: message_id, publication_field: publication_payload,
        }})
        if result.matched_count != 1:
            raise MatchMessagePublicationError(expected.match_id, expected.player)
        remember_publication(publication)
        updated_content = {}
        if final_role:
            updated_content = final_match_content_edit(message)
        elif existing_message is not None and replace_controls and content is not None:
            updated_content = {"content": content}
        if existing_message is None or replace_controls:
            await edit_channel_message(message, embed=final_embeds, components=list(components),
                                       require_confirmation=public_final, **updated_content)
            if not public and existing_message is None:
                await message.pin()
        else:
            await edit_channel_message(message, embed=final_embeds, require_confirmation=public_final, **updated_content)
        published = publication.model_copy(update={"pending": False})
        result = await collection.update_one(
            {**query, field: message_id, publication_field: publication_payload},
            {"$set": {publication_field: published.model_dump(mode="json", exclude_defaults=True)}},
        )
        if result.matched_count != 1:
            raise MatchMessagePublicationError(expected.match_id, expected.player)
        remember_publication(published)
    except (PyMongoError, ipy.errors.HTTPException, MatchMessagePublicationError):
        await _mark_incomplete(message, embed, preserve_controls=existing_message is not None)
        raise
    except anyio.get_cancelled_exc_class():
        with anyio.move_on_after(10, shield=True) as cleanup:
            await _mark_incomplete(message, embed, preserve_controls=existing_message is not None)
        if cleanup.cancel_called:
            logging.error("Timed out marking cancelled match message %s incomplete", message.id)
        raise

    if not public and old_message_id and int(old_message_id) != int(message.id):
        try:
            old_message = await ctx.channel.fetch_message(old_message_id)
            if old_message:
                await old_message.delete()
        except ipy.errors.HTTPException:
            logging.exception("Unable to remove previous match message %s", old_message_id)
    return message


async def publish_match_message(
        ctx: ipy.InteractionContext,
        match: Match,
        expected: MatchMessageState,
        *,
        embed: ipy.Embed,
        content: str | None = None,
        components: Sequence[ipy.ActionRow] | None = None,
        existing_message: ipy.Message | None = None,
        replace_thread_controls: bool = False,
        public_channel: ipy.GuildText | None = None,
) -> ipy.Message:
    async with match_message_lock(match.thread or ctx.channel_id):
        return await _publish_match_message(
            ctx, match, expected, embed=embed, content=content, components=components,
            existing_message=existing_message, replace_thread_controls=replace_thread_controls,
            public_channel=public_channel,
        )
