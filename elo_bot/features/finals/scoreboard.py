"""The live scoreboard on a Final match's announcement: what it shows and when it refreshes."""
import logging
from collections.abc import Sequence

import anyio
import interactions as ipy
from aiohttp import ClientError
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from elo_bot.core.finals import FINAL_DISTRICTS, FinalError
from elo_bot.core.match_results import is_valid_match_result_entry
from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import EloFinal, Match
from elo_bot.db.sequential_models import LIVE_SIDE, HelperSequentialRun
from elo_bot.discord.mentions import member_usernames
from elo_bot.discord.message_edits import MessageEditUnconfirmed
from elo_bot.features.finals.announcement_board import (
    SHOWN_BOARDS,
    attach_scoreboard,
    board_lock,
    shows_scoreboard,
)
from elo_bot.features.finals.labels import match_mode
from elo_bot.features.finals.rendering import Scoreboard, ScoreCell, render_board
from elo_bot.features.hosting.sequential.policy import HELPER_DISTRICT_NAMES
from elo_bot.features.hosting.sequential.runs import latest_run, run_result
from elo_bot.features.hosting.sequential.scores import outcome_side
from elo_bot.integrations.helper_api import HelperSequentialScore

_AVATARS: dict[str, bytes] = {}
# Errors a render or edit can end with; the next refresh retries.
REFRESH_ERRORS = (ipy.errors.HTTPException, MessageEditUnconfirmed, FinalError, PyMongoError, ClientError, OSError)


async def scoreboard_members(guild: ipy.Guild, contestants: Sequence[str], *, with_avatars: bool
                             ) -> tuple[dict[str, ipy.Member | None], dict[str, bytes]]:
    """Fetch the contestants and, for a scoreboard, their avatars; either may be missing."""
    members, avatars = {}, {}
    for user in contestants:
        member = None
        try:
            with anyio.fail_after(5):
                member = await guild.fetch_member(user)
        except (ipy.errors.HTTPException, ClientError, TimeoutError, OSError):
            member = None
        members[user] = member
        if not (with_avatars and member and member.display_avatar):
            continue
        # A live board re-renders on every score change; an avatar is downloaded again only when it changes.
        url = member.display_avatar.url
        if url not in _AVATARS:
            try:
                with anyio.fail_after(5):
                    _AVATARS[url] = await member.display_avatar.fetch(extension=".png", size=256)
            except (ipy.errors.HTTPException, ClientError, TimeoutError, OSError):
                continue
        avatars[user] = _AVATARS[url]
    return members, avatars


def helper_cell(score: HelperSequentialScore) -> ScoreCell:
    if score.status == "complete" and score.stars_gained is not None and score.destruction_gained is not None:
        return score.stars_gained, score.destruction_gained
    # Until Helper confirms the counted attacks, the first two not known to be invalid stand in for them.
    counted = [attack for attack in score.attacks if attack.selected_for_score is not False][:2]
    latest = next((attack for attack in reversed(counted) if attack.destruction is not None), None)
    return (latest.stars, latest.destruction) if latest else (None, None)


def live_board(match: Match, run: HelperSequentialRun | None) -> Scoreboard:
    """Stored scores, with Helper's live values for districts that have none yet."""
    helper: dict[tuple[int, int], ScoreCell] = {}
    if run is not None and (result := run_result(run)) is not None:
        for player, challenges in result.challenges.items():
            for code, challenge in challenges.items():
                district = HELPER_DISTRICT_NAMES.get(code)
                if district in FINAL_DISTRICTS:
                    helper[outcome_side(run, player), FINAL_DISTRICTS.index(district)] = helper_cell(challenge.score)
    cells = {}
    for side, participant in enumerate(match.participants[:2]):
        row = []
        for index in range(len(FINAL_DISTRICTS)):
            entry = participant.result[index] if index < len(participant.result) else None
            if entry and is_valid_match_result_entry(entry):
                row.append((get_stars(entry), get_destruction(entry)))
            else:
                row.append(helper.get((side, index), (None, None)))
        cells[participant.user_id] = row
    contestants = (match.participants[0].user_id, match.participants[1].user_id)
    return Scoreboard(contestants, cells)


def is_live_announcement(match: Match | None) -> bool:
    """A live Final match being played now whose result is not saved yet; war-style matches are never announced."""
    return (match is not None and match.final_id is not None and match_mode(match) == "live" and bool(match.msg)
            and match.routing_channel_id is not None and match.final_result_operation is None
            and not (match.public_message_publication and match.public_message_publication.pending))


async def render_for(final: EloFinal, guild: ipy.Guild, board: Scoreboard) -> bytes:
    members, avatars = await scoreboard_members(guild, board.contestants, with_avatars=True)
    return await anyio.to_thread.run_sync(render_board, final, board, avatars, member_usernames(members))


async def refresh_live_scoreboard(bot: ipy.Client, match_id: PydanticObjectId, *, verify: bool = False) -> None:
    """Show the current board on a live Final match's announcement.

    Unchanged scores are skipped unless ``verify`` also checks that the announcement still shows its board.
    Failures are logged; the next refresh retries.
    """
    try:
        async with board_lock(match_id):
            match = await Match.get(match_id)
            if not is_live_announcement(match):
                return
            final = await EloFinal.get(PydanticObjectId(match.final_id))
            if final is None:
                return
            run = await latest_run(match.id, LIVE_SIDE)
            if run is not None and (run.final_contestant_revision, run.final_attempt) != (
                    match.final_contestant_revision, match.final_attempt):
                run = None
            board = live_board(match, run)
            fingerprint = repr((board, [final.player_nicknames.get(user) for user in board.contestants]))
            if SHOWN_BOARDS.get(match.id) == fingerprint and not verify:
                return
            channel = await bot.fetch_channel(match.routing_channel_id)
            message = await channel.fetch_message(int(match.msg)) if channel else None
            if message is None or message.author.id != bot.user.id:
                return
            if SHOWN_BOARDS.get(match.id) == fingerprint and shows_scoreboard(message):
                return
            await attach_scoreboard(message, await render_for(final, channel.guild, board), ended=False)
            SHOWN_BOARDS[match.id] = fingerprint
    except REFRESH_ERRORS:
        logging.exception("Could not refresh the live scoreboard of Final match %s", match_id)


async def refresh_live_scoreboards(bot: ipy.Client) -> None:
    final = await EloFinal.find_one({"active": True})
    if final is None:
        return
    for node in final.nodes.values():
        if node.match_id is not None and node.result_id is None:
            await refresh_live_scoreboard(bot, node.match_id, verify=True)


async def result_announcement(bot: ipy.Client, final: EloFinal, source_match_id: str | None,
                              public_message_id: str | None, public_send_attempted: bool) -> ipy.Message | None:
    """The announcement that shows a played result's board in place of a separate Final-channel result post.

    A result that already has its own Final-channel post keeps updating that post.
    """
    if public_message_id is None and public_send_attempted:
        return None
    source = await Match.get(PydanticObjectId(source_match_id)) if source_match_id else None
    if (source is None or source.is_war or not source.msg or source.routing_channel_id != final.channel_id
            or public_message_id not in (None, source.msg)):
        return None
    channel = await bot.fetch_channel(final.channel_id)
    message = await channel.fetch_message(int(source.msg)) if channel else None
    return message if message is not None and message.author.id == bot.user.id else None
