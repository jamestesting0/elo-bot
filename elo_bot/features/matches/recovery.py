from elo_bot.discord.message_edits import MessageEditUnconfirmed, edit_channel_message
from elo_bot.core.finals import is_final_match
from copy import deepcopy
import logging

import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.config.ids import MATCH_CHANNEL
from elo_bot.features.matches.message_lock import match_message_lock
from elo_bot.features.matches.messages import (
    _PUBLICATION_PLACEHOLDERS, has_match_controls, link_rows, mark_match_message_ended, match_message_embeds,
    match_title, match_title_parts, reason_description,
)
from elo_bot.features.matches.publication_state import restore_match_publication
from elo_bot.core.match_results import is_valid_match_result_entry
from elo_bot.db import Match
from elo_bot.db.final_models import FinalMatchResult


_MATCH_TITLES = frozenset((
    "**Match**", "**Match Started**", "**Match Scheduled**", "**Match Rescheduled**", "**Match Ended**",
))


def _is_match_message(message: ipy.Message, bot: ipy.Client) -> bool:
    return bool(
        message.author.id == bot.user.id and message.embeds
        and match_title_parts(message.embeds[0].title)[1] in _MATCH_TITLES
        and (message.embeds[0].description in _PUBLICATION_PLACEHOLDERS
             # Host and Host Clan are left out until set, so a fresh schedule may carry only Time.
             or any(field.name in ("**Time**", "**Host Clan**", "**Players**") for field in message.embeds[0].fields))
    )


async def _repair_message(message: ipy.Message, *, bound: bool, ended: bool, active: bool,
                          clear_controls: bool = False, description: str | None = None) -> None:
    if not message.embeds:
        return
    code, status = match_title_parts(message.embeds[0].title)
    pending = any(embed.description in _PUBLICATION_PLACEHOLDERS for embed in message.embeds)
    if status == "**Match has Ended**":
        if pending:
            await edit_channel_message(message, embeds=match_message_embeds(message.embeds))
    elif ended or status == "**Match Ended**":
        await mark_match_message_ended(message, clear_controls=clear_controls, description=description)
    elif bound and active and status in (
            "**Match Started**", "**Match Scheduled**", "**Match Rescheduled**",
    ):
        if pending:
            await edit_channel_message(message, embeds=match_message_embeds(message.embeds))
    elif pending or not bound or not active:
        if status == "**Match Aborted**":
            if has_match_controls(message.components):
                await edit_channel_message(message, components=link_rows(message.components))
            return
        description = (
            "This message could not be verified against the current match. "
            "Ask a staff member to check the match status."
        )
        if (status == "**Match Update Incomplete**"
                and message.embeds[0].description == description and not pending
                and not has_match_controls(message.components)):
            return
        embeds = deepcopy(message.embeds)
        embeds[0].title = match_title("**Match Update Incomplete**", code)
        embeds[0].description = description
        logging.warning(
            "Match message recovery could not restore message %s: bound=%s active=%s title=%r placeholder=%s",
            message.id, bound, active, message.embeds[0].title, pending,
        )
        await edit_channel_message(message, embeds=match_message_embeds(embeds), components=link_rows(message.components))


async def _attempt_repair_message(message: ipy.Message, *, bound: bool, ended: bool, active: bool,
                          match: Match | None = None,
                          player: int | None = None, clear_controls: bool = False,
                          description: str | None = None) -> None:
    try:
        publication = (match.public_message_publication if player is None else match.message_publications[player]) \
            if match is not None else None
        interrupted = bool(publication and publication.pending) or bool(message.embeds) and (
            match_title_parts(message.embeds[0].title)[1] in ("**Match**", "**Match Update Incomplete**")
            or any(embed.description in _PUBLICATION_PLACEHOLDERS for embed in message.embeds)
        )
        if (bound and active and not ended and interrupted and match is not None
                and await restore_match_publication(message, match, player)):
            logging.info("Restored match publication for message %s, side %s", message.id, player)
            return
        await _repair_message(message, bound=bound, ended=ended, active=active, clear_controls=clear_controls,
                              description=description)
    except (ipy.errors.HTTPException, PyMongoError, MessageEditUnconfirmed):
        logging.exception("Unable to repair match message %s; retrying on the next sweep", message.id)


async def _repair_match(bot: ipy.Client, match: Match) -> None:
    completed = bool(match.result_operation and match.result_operation.completed) or (
        is_final_match(match) and bool(match.final_result_id)
    )
    side_ended = [
        completed or (len(side.result) == len(match.final_districts) and all(
            result is not None and is_valid_match_result_entry(result) for result in side.result
        )) for side in match.participants
    ]
    ended = len(side_ended) == 2 and all(side_ended)
    # A Final result's reason stays on its ended embeds, also when the edit after submission failed.
    result = await FinalMatchResult.get(match.final_result_id) if completed and match.final_result_id else None
    description = reason_description(result.reason) if result else None
    channel = await bot.fetch_channel(int(match.thread))
    if channel is None:
        return
    bound = {int(message_id): player for player, message_id in enumerate(match.old_msgs) if message_id}
    seen: set[int] = set()
    async for message in channel.history(limit=0):
        message_id = int(message.id)
        if message_id not in bound and not _is_match_message(message, bot):
            continue
        seen.add(message_id)
        player = bound.get(message_id)
        await _attempt_repair_message(
            message, bound=player is not None,
            ended=side_ended[player] if player is not None and match.is_war else ended,
            active=bool(match.times[player]) if player is not None else False,
            match=match, player=player, clear_controls=player is not None and completed and not match.is_war,
            description=description if player is not None else None,
        )
    for message_id, player in bound.items():
        if message_id in seen:
            continue
        try:
            message = await channel.fetch_message(message_id)
        except ipy.errors.NotFound:
            continue
        except ipy.errors.HTTPException:
            logging.exception("Unable to fetch match message %s; retrying on the next sweep", message_id)
            continue
        if message is not None:
            await _attempt_repair_message(
                message, bound=True, ended=side_ended[player] if match.is_war else ended,
                active=bool(match.times[player]),
                match=match, player=player, clear_controls=completed and not match.is_war,
                description=description,
            )
    if match.msg:
        public = await bot.fetch_channel(match.routing_channel_id if is_final_match(match)
                                        else MATCH_CHANNEL)
        if public is None:
            return
        try:
            message = await public.fetch_message(int(match.msg))
        except ipy.errors.NotFound:
            return
        if message is not None and (ended or match.public_message_publication or _is_match_message(message, bot)):
            await _attempt_repair_message(
                message, bound=True, ended=ended, active=any(match.times), match=match,
                clear_controls=ended and is_final_match(match), description=description,
            )


async def repair_match_messages(bot: ipy.Client) -> None:
    """Repair interrupted publications without inferring a run's Started/Scheduled status."""
    async for snapshot in Match.find({"thread": {"$ne": None}}):
        try:
            async with match_message_lock(snapshot.thread):
                match = await Match.get(snapshot.id)
                if match is not None and match.thread == snapshot.thread:
                    await _repair_match(bot, match)
        except (ipy.errors.HTTPException, PyMongoError):
            logging.exception("Unable to repair messages for match %s; retrying on the next sweep", snapshot.id)
