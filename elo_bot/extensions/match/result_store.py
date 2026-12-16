from collections.abc import Mapping
from hashlib import blake2s
import json
import logging
import re
from typing import assert_never
from uuid import uuid4

import anyio
from beanie import PydanticObjectId
import interactions as ipy
from interactions import utils
from pydantic import JsonValue
from pymongo.errors import PyMongoError

import elo_bot.features.hosting.live.result_store as live_result_store
import elo_bot.features.hosting.war.result_store as result_store
import elo_bot.features.hosting.war.result_store_ui as result_store_ui
from elo_bot.config.emojis import (
    ERROR_EMOJI,
    IMPORTANT_EMOJI,
    SUCCESS_EMOJI,
)
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.config.presentation import (
    ORDINAL_REPRESENTATIONS,
)
from elo_bot.core.finals import FINAL_DISTRICTS, is_final_match, FinalError
from elo_bot.core.match_results import (
    MATCH_RESULT_ENTRY_COUNT,
    ResultDetectionType,
    is_match_decided,
    is_valid_match_result_entry,
)
from elo_bot.db import Clan, EloFinal, HelperTask, Match
from elo_bot.db.match_models import RESULT_COMPLETION_STEPS, UNBOUND_COMPLETION_STEPS
from elo_bot.discord.decorators import acknowledge_privately
from elo_bot.discord.concurrency import CHANNEL_USER_CONCURRENCY_BUCKET
from elo_bot.discord.interactions import reply_privately
from elo_bot.discord.message_edits import MessageEditUnconfirmed
from elo_bot.extensions.match.groups import result_group
from elo_bot.features.hosting.self_hosted.invitations import invite_eligible_players
from elo_bot.features.matches.controls import (
    check_match_control, reject_outdated_match_control, check_current_match, update_match, is_non_player_staff,
)
from elo_bot.features.matches.timing import awaiting_scheduled_start
from elo_bot.features.matches.message_lock import coordinated_match_message, match_message_lock
from elo_bot.features.matches.messages import (
    MatchMessageState,
    mark_match_message_ended,
)
from elo_bot.features.matches.resources import (
    free_clan, occupied_by_side, remove_helper_task, remove_helper_task_by_id,
)
from elo_bot.features.queue.matching import autoqueue_completed_match_participants
from elo_bot.features.results.operations import (
    result_input_error,
)
from elo_bot.features.hosting.sequential.runs import open_run_refusal
from elo_bot.integrations.helper_api import HelperScoreAttackLimit
from elo_bot.features.finals.result_ui import SCORE_PLACEHOLDER, require_source_result_role


# The completion steps that must never run twice; they claim their key before running.
_UNREPEATABLE_STEPS = frozenset({"notice", "autoqueue"})


def _live_result_revision(match: Match) -> str:
    scores = json.dumps([participant.result for participant in match.participants]).encode()
    return f"live_{blake2s(scores, digest_size=8).hexdigest()}"


def side_result_revision(results: list[str]) -> str:
    """The version of one side's results that a war Store Result form was prefilled with."""
    return blake2s(json.dumps(list(results)).encode(), digest_size=8).hexdigest()


def match_result_revision(match: Match) -> str:
    """The version of both players' results that a Submit Result form was prefilled with."""
    scores = [[score or "" for score in participant.result] for participant in match.participants[:2]]
    return blake2s(json.dumps(scores).encode(), digest_size=8).hexdigest()


def _due_completion_steps(owed: Mapping[str, JsonValue]) -> list[str]:
    return [
        step for step in RESULT_COMPLETION_STEPS
        if (owed.get(step) is True if step in _UNREPEATABLE_STEPS else owed.get(step) not in (None, False))
    ]


def _results_text(results: list[str]) -> str:
    return ", ".join(f"`{result}`" if result else "not set" for result in results)


async def _completion_steps(match: Match, player: int) -> dict[str, JsonValue]:
    """The steps a side owes as its scores complete, with the clan occupancy and Helper task it holds now."""
    user_id = match.participants[player].user_id
    steps: dict[str, JsonValue] = dict.fromkeys(UNBOUND_COMPLETION_STEPS, True)
    tag = match.host_clans[player]
    clan = await Clan.find_one(Clan.tag == tag) if tag else None
    if clan and occupied_by_side(clan.availability_str, match.thread, user_id):
        steps["clan"] = {"tag": tag, "availability": clan.availability_str}
    task = await HelperTask.find_one({"thread": match.thread, "player_id": user_id})
    if task:
        steps["helper"] = str(task.id)
    return {step: steps[step] for step in RESULT_COMPLETION_STEPS if step in steps}


async def _end_stored_side_message(bot: ipy.Client, match: Match, player: int) -> bool:
    """Mark the side's bound message ended, if it still shows this side's stored scores; False when Discord or the
    database failed, so the edit is still owed. A deleted message (404) has nothing left to end."""
    old_message_id = match.old_msgs[player]
    if old_message_id:
        try:
            async with match_message_lock(match.thread):
                current = await Match.find_one({"token": match.token})
                if (current and current.id == match.id and current.thread == match.thread
                        and current.old_msgs[player] == old_message_id
                        and current.participants[player].user_id == match.participants[player].user_id
                        and current.participants[player].result == match.participants[player].result):
                    try:
                        channel = await bot.fetch_channel(int(match.thread))
                        message = await channel.fetch_message(old_message_id) if channel else None
                    except TypeError:
                        # interactions.py 6.0 hands None to its cache when a fetch exhausts its retries (e.g. 502s).
                        logging.warning("Fetching stored result message %s for match %s failed; it remains owed",
                                        old_message_id, match.token, exc_info=True)
                        return False
                    if message is not None:
                        await mark_match_message_ended(message, require_confirmation=True)
        except ipy.errors.NotFound:
            pass
        except (ipy.errors.HTTPException, PyMongoError, MessageEditUnconfirmed):
            logging.exception(
                "Stored result message %s remains pending recovery for match %s", old_message_id, match.token,
            )
            return False
    return True


class MatchResultStoreCommands:
    @ipy.component_callback(re.compile(r"^match_result_store\|\w+\|\w+$"))
    async def result_store_button(self, ctx: ipy.ComponentContext):
        _, token, index = ctx.custom_id.split("|")
        index = int(index)

        match = await Match.find_one(Match.token == token)
        if match is None:
            await ctx.edit_origin(components=utils.misc_utils.disable_components(*ctx.message.components))
            await reply_privately(ctx, f"{ERROR_EMOJI} Unable to fetch a valid match, the match has probably ended.")
            return

        if is_final_match(match):
            try:
                final = await require_source_result_role(ctx, match)
            except FinalError as error:
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        if not await check_match_control(ctx, match, index):
            return
        if reason := result_input_error(match):
            await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
            return
        if not match.is_war:
            if await self._check_live_result_control(ctx, match):
                await ctx.send_modal(self._live_result_form(match))
            return
        if refusal := await open_run_refusal(match, index):
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return
        if awaiting_scheduled_start(match, index) and not is_non_player_staff(match, ctx.author):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                           ephemeral=True)
            return

        # identify whether the clicker is one of the two players
        user_ids = [p.user_id for p in (match.participants or [])[:2]]
        is_player = str(ctx.author.id) in {str(uid) for uid in user_ids if uid}

        # if the clicker is a player, they can only submit if they are also the host for this side.
        current_host = match.hosts[index]
        if is_player and str(ctx.author.id) != str(current_host):
            await ctx.send(f"{ERROR_EMOJI} You cannot use submit results as one of the players.", ephemeral=True)
            return
        if not is_player and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                           ephemeral=True)
            return

        await ctx.send_modal(await self._war_result_form(match, token, index, final=final if is_final_match(match) else None))

    async def _war_result_form(self, match: Match, token: str, index: int, *, final: EloFinal | None = None) -> ipy.Modal:
        results = match.participants[index].result
        custom_id = f"store_modal|{token}|{index}|{side_result_revision(results)}"
        # Blank lines keep unplayed districts empty, so partial results survive a reopen.
        value = "\n".join(result or "" for result in results) if any(results) else None
        if final is not None:
            return ipy.Modal(ipy.ParagraphText(
                label="District results", custom_id="scores", max_length=100, value=value,
                placeholder=SCORE_PLACEHOLDER, required=False,
            ), title=f"Season {final.season_number} Final · {match.final_node_id}", custom_id=custom_id)

        player = await self.bot.fetch_user(match.participants[index].user_id)
        title = f"{player} Result Submission" if player else "Result Submission"
        if len(title) > 45:
            prefix = str(player)[:45 - len(" Result Submission")].rstrip()
            title = f"{prefix} Result Submission" if prefix else "Result Submission"

        return ipy.Modal(
            ipy.ParagraphText(
                label="Result",
                placeholder="Format: [stars].[destruction]\n"
                            "E.g, 2 stars 83% -> 2.83\n"
                            "Separate results with line breaks",
                value=value,
                max_length=100,
                custom_id="results",
                required=False,
            ),
            title=title,
            custom_id=custom_id,
        )

    # A war side's form carries the version of the results it was prefilled with; forms opened before it did
    # have none and are refused as outdated.
    @ipy.modal_callback(re.compile(r"^store_modal\|\w+\|\w+(\|[0-9a-f]{16})?$"))
    @acknowledge_privately
    @coordinated_match_message
    async def result_store_modal(self, ctx: ipy.ModalContext, **response):
        _, token, selection, *prefilled = ctx.custom_id.split("|")
        is_live_form = selection.startswith("live_")
        index = 0 if is_live_form else int(selection)
        opponent_index = 0 if index else 1

        match = await Match.find_one(Match.token == token)
        if match is None:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a valid match.", ephemeral=True)
            return

        if is_final_match(match):
            try:
                await require_source_result_role(ctx, match)
            except FinalError as error:
                await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
                return
        if not await check_match_control(ctx, match, index):
            return
        if reason := result_input_error(match):
            await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
            return
        if not match.is_war:
            if await self._check_live_result_control(ctx, match):
                if selection != _live_result_revision(match):
                    await ctx.send(f"{ERROR_EMOJI} The scores changed. Reopen **Store Result** and try again.",
                                   ephemeral=True)
                else:
                    await self._store_live_result_form(ctx, match, response)
            return
        if is_live_form:
            await reject_outdated_match_control(ctx)
            return
        expected = MatchMessageState.capture(match, index)

        # Like any war side, a Final side may be stored partially: Submit Result fills unplayed districts with 0.00.
        final = is_final_match(match)
        count = len(FINAL_DISTRICTS) if final else MATCH_RESULT_ENTRY_COUNT
        entries = (response.get("scores" if final else "results") or "").splitlines()
        if len(entries) > count:
            await ctx.send(f"{ERROR_EMOJI} Enter at most {'seven' if final else 'three'} results, one per line.",
                           ephemeral=True)
            return
        entries += [""] * (count - len(entries))
        response = {f"result{position + 1}": entry for position, entry in enumerate(entries)}

        # resolve players from the participant list
        is_player = str(ctx.author.id) in {participant.user_id for participant in match.participants}
        if is_player and str(ctx.author.id) != str(match.hosts[index]):
            await ctx.send(f"{ERROR_EMOJI} You cannot use submit results as one of the players.", ephemeral=True)
            return
        if (not is_player or awaiting_scheduled_start(match, index)) and not is_non_player_staff(match, ctx.author):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!",
                           ephemeral=True)
            return
        # An older form must not overwrite results stored after it opened.
        current = match.participants[index].result
        if prefilled != [side_result_revision(current)]:
            await ctx.send(f"{ERROR_EMOJI} These results changed after the form opened. They are now "
                           f"{_results_text(current)}. Reopen **Store Result** to change them.", ephemeral=True)
            return
        player_id = match.participants[index].user_id
        player = await self.bot.fetch_user(int(player_id))

        # validate and stage updates to participant results
        updates = {}
        count = 0
        for result in response.values():
            if result and not is_valid_match_result_entry(result):
                await ctx.send(
                    f"{ERROR_EMOJI} The formatting of the {ORDINAL_REPRESENTATIONS[count]} "
                    f"result is incorrect. E.g., 2 stars 88% should be submitted as `2.88`.",
                    ephemeral=True,
                )
                return

            value = "" if not result else result
            updates[f"participants.{index}.result.{count}"] = value
            count += 1

        updated_results = list(match.participants[index].result)
        for position, value in enumerate(response.values()):
            updated_results[position] = value or ""
        if all(updated_results):
            updates[f"submitters.{index}"] = str(ctx.author.id)
        # Completing the side records each completion step it owes, in the same write, so steps a failure left
        # undone are finished by the next submission of the same side.
        completes = all(updated_results) and not all(current)
        owed: dict[str, JsonValue] = {}
        if completes:
            owed = await _completion_steps(match, index)
            updates[f"result_completion_pending.{index}"] = owed
        if updates:
            if all(updated_results):
                await match.ensure_submitters()
            write = await update_match(match,
                {**expected.binding_filter(), "result_operation": None,
                 "final_result_id": None, "final_result_operation": None, "final_superseded": {"$ne": True},
                 "$or": [{"autowin_winner_id": None}, {"autowin_completed": True}],
                 f"participants.{index}.result": list(match.participants[index].result)},
                {"$set": updates},
            )
            if not write:
                fresh = await Match.find_one(Match.token == token)
                if fresh and (reason := result_input_error(fresh)):
                    await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
                else:
                    await reject_outdated_match_control(ctx)
                return
        match.participants[index].result = updated_results
        if all(updated_results):
            match.submitters[index] = str(ctx.author.id)
            await invite_eligible_players(self.bot, (player_id,))

        # reuse in-memory for checks/DM composition
        player_results = match.participants[index].result
        opponent_results = match.participants[opponent_index].result

        # Completion runs before the reply, so a failed reply cannot skip it. The clicked Store Result message is the
        # side's bound message, which the side_message step marks ended.
        unfinished: frozenset[str] = frozenset()
        if all(player_results):
            if not completes:
                # A side completed before the marker existed may still show Match Started; ending its message is
                # idempotent, so a re-save without a marker tries it again.
                owed = match.result_completion_pending.get(str(index), {"side_message": True})
            unfinished = await self._complete_stored_side(match, index, player, owed)
        message_note = (f"\n{IMPORTANT_EMOJI} *The match message could not be updated. Store this result again to "
                        f"retry.*" if "side_message" in unfinished else "")

        if all(player_results) and all(opponent_results):
            submit_button = ipy.Button(
                style=ipy.ButtonStyle.GRAY,
                label="Submit Result",
                custom_id=f"submit_button|{token}",
                emoji=ipy.PartialEmoji(name="📥"),
            )

            await ctx.send(
                f"{SUCCESS_EMOJI} You have stored the match result for {player.mention}.\n\n"
                f"{IMPORTANT_EMOJI} *Both players' matches are recorded, you may submit them now!*{message_note}",
                components=submit_button,
                ephemeral=True,
            )
        else:
            await ctx.send(
                f"{SUCCESS_EMOJI} You have stored the match result for {player.mention}.\n\n"
                f"{IMPORTANT_EMOJI} *Please kick the player out of the clan once the attacks are done!*{message_note}",
                ephemeral=True,
            )

    async def _check_live_result_control(self, ctx: ipy.ComponentContext | ipy.ModalContext, match: Match) -> bool:
        if not match.times[0] or not match.host_clans[0]:
            await ctx.send(f"{ERROR_EMOJI} A live match has not been initiated.", ephemeral=True)
            return False
        if not is_final_match(match) and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to store results.", ephemeral=True)
            return False
        if str(ctx.author.id) in {participant.user_id for participant in match.participants}:
            await ctx.send(f"{ERROR_EMOJI} You cannot store your own match result.", ephemeral=True)
            return False
        if refusal := await open_run_refusal(match):
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return False
        return True

    @staticmethod
    def _live_result_form(match: Match) -> ipy.Modal:
        final = is_final_match(match)
        return ipy.Modal(
            *(ipy.ParagraphText(
                label=f"Player {player + 1}", custom_id=f"results{player}", required=final, max_length=100,
                placeholder=SCORE_PLACEHOLDER if final else "One stars.destruction score per district, e.g. 2.83",
                value="\n".join(score or "" for score in participant.result) if any(participant.result) else None,
            ) for player, participant in enumerate(match.participants)),
            title="Store Live Match Results", custom_id=f"store_modal|{match.token}|{_live_result_revision(match)}",
        )

    async def _store_live_result_form(self, ctx: ipy.ModalContext, match: Match, response: dict[str, str | None]) -> None:
        final = is_final_match(match)
        count = 7 if final else MATCH_RESULT_ENTRY_COUNT
        query = {
            **MatchMessageState.capture(match, 0).binding_filter(), "result_operation": None,
            "is_autowin": {"$ne": True}, "$or": [{"autowin_winner_id": None}, {"autowin_completed": True}],
        }
        updates = {}
        complete = True
        for player, participant in enumerate(match.participants):
            entries = (response.get(f"results{player}") or "").splitlines()
            if (len(entries) > count or (final and (len(entries) != count or not all(entries)))
                    or any(entry and not is_valid_match_result_entry(entry) for entry in entries)):
                await ctx.send(
                    f"{ERROR_EMOJI} Enter valid scores for Player {player + 1}, one per district (e.g. `2.83`).",
                    ephemeral=True,
                )
                return
            entries += [""] * (count - len(entries))
            field = f"participants.{player}.result"
            query[field] = list(participant.result)
            side_complete = all(entries)
            complete = complete and side_complete
            if entries != [score or "" for score in participant.result]:
                updates[field] = entries
                updates[f"submitters.{player}"] = str(ctx.author.id) if side_complete else None

        if updates:
            await match.ensure_submitters()
            if not await update_match(match, query, {"$set": updates}):
                await ctx.send(f"{ERROR_EMOJI} The match changed. Check the current scores before retrying.",
                               ephemeral=True)
                return
        if complete:
            await ctx.send(f"{SUCCESS_EMOJI} Both results stored.", ephemeral=True, components=ipy.Button(
                style=ipy.ButtonStyle.GRAY, label="Submit Result", emoji="📥", custom_id=f"submit_button|{match.token}",
            ))
        elif updates:
            await ctx.send(f"{SUCCESS_EMOJI} Scores saved.", ephemeral=True)
        else:
            await ctx.send("No scores changed.", ephemeral=True)

    async def _store_partial_match_results(
            self,
            ctx: ipy.ModalContext,
            token: str,
            parsed: tuple[list[str], list[str]],
            expected_revision: str | None,
    ) -> None:
        lock = result_store.RESULT_FINALIZATION_LOCKS.setdefault(token, anyio.Lock())
        async with lock:
            match = await Match.find_one(Match.token == token)
            if match is None or len(match.participants) < 2:
                await ctx.send(
                    f"{ERROR_EMOJI} It seems like the match is invalid, you may delete the thread.",
                    ephemeral=True,
                )
                return
            if match.thread:
                async with match_message_lock(match.thread):
                    await self._store_partial_match_results_locked(ctx, token, parsed, expected_revision)
            else:
                await self._store_partial_match_results_locked(ctx, token, parsed, expected_revision)

    async def _store_partial_match_results_locked(
            self,
            ctx: ipy.ModalContext,
            token: str,
            parsed: tuple[list[str], list[str]],
            expected_revision: str | None,
    ) -> None:
        match = await Match.find_one(Match.token == token)
        if match is None or len(match.participants) < 2:
            await ctx.send(
                f"{ERROR_EMOJI} It seems like the match is invalid, you may delete the thread.",
                ephemeral=True,
            )
            return
        if is_final_match(match):
            await ctx.send(f"{ERROR_EMOJI} The match setup changed. Use the latest match message.", ephemeral=True)
            return

        owner_id = str(self.bot.owner.id) if getattr(self.bot, "owner", None) is not None else None
        participant_ids = {participant.user_id for participant in match.participants}
        if str(ctx.author.id) in participant_ids and str(ctx.author.id) != owner_id:
            await ctx.send(f"{ERROR_EMOJI} You cannot submit results as one of the players.", ephemeral=True)
            return
        if str(ctx.author.id) != owner_id and not any(ctx.author.has_role(role) for role in LVL2_ROLES):
            await ctx.send(f"{ERROR_EMOJI} You do not have permission to interact with this component!", ephemeral=True)
            return

        if reason := result_input_error(match):
            await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
            return
        channel_name = getattr(ctx.channel, "name", None)
        if (
                token in self._pending_match_thread_renames
                or is_match_decided(match)
                or (isinstance(channel_name, str) and "🔴" in channel_name)
        ):
            await ctx.send(f"{ERROR_EMOJI} The match has already ended, you cannot submit again.", ephemeral=True)
            return
        if refusal := await open_run_refusal(match):
            await ctx.send(f"{ERROR_EMOJI} {refusal}", ephemeral=True)
            return
        if expected_revision != match_result_revision(match):
            await ctx.send(
                f"{ERROR_EMOJI} The scores changed after the form opened. Reopen **Submit Result** and try again.",
                ephemeral=True,
            )
            return

        current_scores = [[score or "" for score in participant.result] for participant in match.participants[:2]]
        changed = [parsed[side] != current_scores[side] for side in (0, 1)]
        now_complete = [all(parsed[side]) for side in (0, 1)]
        completes = [now_complete[side] and not all(current_scores[side]) for side in (0, 1)]

        query: dict[str, JsonValue | PydanticObjectId] = {
            "_id": match.id,
            "is_war": {"$ne": False} if match.is_war else False,
            "result_operation": None,
            "recorded_match_id": None,
            "final_result_id": None,
            "final_result_operation": None,
            "final_superseded": {"$ne": True},
            "is_autowin": {"$ne": True},
            "autowin_winner_id": None,
            "autowin_completed": {"$ne": True},
            "participants.0.user_id": match.participants[0].user_id,
            "participants.1.user_id": match.participants[1].user_id,
            "participants.0.result": list(match.participants[0].result),
            "participants.1.result": list(match.participants[1].result),
        }
        updates: dict[str, JsonValue] = {}
        for side in (0, 1):
            if changed[side]:
                updates[f"participants.{side}.result"] = parsed[side]
                updates[f"submitters.{side}"] = str(ctx.author.id) if now_complete[side] else None

        completed_side: int | None = None
        owed: dict[str, JsonValue] = {}
        if match.is_war:
            for side in (0, 1):
                if completes[side]:
                    completed_side = side
                    owed = await _completion_steps(match, side)
                    updates[f"result_completion_pending.{side}"] = owed
                    query[f"times.{side}"] = match.times[side]
                    query[f"hosts.{side}"] = match.hosts[side]
                    query[f"host_clans.{side}"] = match.host_clans[side]
                    query[f"old_msgs.{side}"] = match.old_msgs[side]
                elif now_complete[side]:
                    pending = match.result_completion_pending.get(str(side))
                    if pending is not None and _due_completion_steps(pending):
                        completed_side = side
                        owed = pending
                    elif changed[side] or not any(changed):
                        completed_side = side
                        owed = pending if pending is not None else {"side_message": True}

        if updates:
            if any(key.startswith("submitters.") for key in updates):
                await match.ensure_submitters()
            if not await update_match(match, query, {"$set": updates}):
                fresh = await Match.find_one(Match.token == token)
                if fresh and (reason := result_input_error(fresh)):
                    await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
                else:
                    await ctx.send(
                        f"{ERROR_EMOJI} The match changed. Reopen **Submit Result** and try again.",
                        ephemeral=True,
                    )
                return
            for side in (0, 1):
                if changed[side]:
                    match.participants[side].result = parsed[side]
                    match.submitters[side] = str(ctx.author.id) if now_complete[side] else None

        if completed_side is not None:
            player_id = match.participants[completed_side].user_id
            if changed[completed_side]:
                await invite_eligible_players(self.bot, (player_id,))
            player = await self.bot.fetch_user(int(player_id))
            unfinished = await self._complete_stored_side(match, completed_side, player, owed)
            message_note = (
                f"\n{IMPORTANT_EMOJI} *The match message could not be updated. Reopen **Submit Result** and submit "
                "again to retry.*"
                if "side_message" in unfinished else ""
            )
            other_side = 1 - completed_side
            summary = (
                f"Stored {player.mention}'s result and saved partial scores for "
                f"<@{match.participants[other_side].user_id}>."
                if changed[other_side] else f"Stored {player.mention}'s result."
            )
            await ctx.send(
                f"{SUCCESS_EMOJI} {summary}\n\n"
                f"{IMPORTANT_EMOJI} *Please kick the player out of the clan once the attacks are done!*{message_note}",
                ephemeral=True,
            )
        elif updates:
            await ctx.send(f"{SUCCESS_EMOJI} Scores saved.", ephemeral=True)
        else:
            await ctx.send("No scores changed.", ephemeral=True)

    async def _complete_stored_side(self, match: Match, player: int, user: ipy.User,
                                    owed: Mapping[str, JsonValue]) -> frozenset[str]:
        """Run the completion steps `player`'s side still owes, each at most once; return the steps left unfinished.

        `owed` maps each step to its stored value. A step that must not repeat (True while owed) claims its key with
        a unique claim first, so concurrent retries cannot both run it; a failure (an exception or a False outcome)
        hands back only that claim, so it never re-owes a newer pending state, and a claim interrupted by a crash is
        never retried. Any other step runs, then removes its key while it still holds the
        same value. The clan and Helper steps act only on the clan occupancy and task recorded for this side, so a
        retry never frees a clan or deletes a task someone took since.

        The steps are independent: one that fails is logged and stays owed for the next submission, and the others
        and the caller's reply still run.
        """
        due = _due_completion_steps(owed)
        if not due:
            return frozenset()
        collection = Match.get_pymongo_collection()
        user_id = match.participants[player].user_id

        async def release_clan(clan: dict) -> None:
            # A played Final side keeps its clan Locked for recording replays until a manager frees it.
            await free_clan(clan["tag"], expected_thread=str(match.thread), expected_availability=clan["availability"],
                            locked=is_final_match(match))

        effects = {
            "notice": lambda _: result_store_ui.notify_stored_result(
                result_store_ui.StoredResultDmRequest(match=match, player=player, user=user)),
            "side_message": lambda _: _end_stored_side_message(self.bot, match, player),
            "clan": release_clan,
            "helper": remove_helper_task_by_id,
            "autoqueue": lambda _: autoqueue_completed_match_participants(self.bot, match.token, (user_id,)),
        }
        side = f"result_completion_pending.{player}"

        async def run(step: str, value: JsonValue) -> bool:
            field = f"{side}.{step}"
            if step in _UNREPEATABLE_STEPS:
                claim = f"claimed {uuid4().hex}"
                write = await collection.update_one({"_id": match.id, field: True}, {"$set": {field: claim}})
                if write.modified_count != 1:
                    return True
                try:
                    done = await effects[step](value)
                except BaseException:
                    await collection.update_one({"_id": match.id, field: claim}, {"$set": {field: True}})
                    raise
                if done is False:
                    await collection.update_one({"_id": match.id, field: claim}, {"$set": {field: True}})
                    return False
                await collection.update_one({"_id": match.id, field: claim}, {"$unset": {field: ""}})
            elif await effects[step](value) is False:
                return False
            else:
                await collection.update_one({"_id": match.id, field: value}, {"$unset": {field: ""}})
            return True

        try:
            # A row from the build that stored one boolean per side gets the per-step keys the claims match.
            await collection.update_one({"_id": match.id, side: True}, {"$set": {side: dict(owed)}})
        except PyMongoError:
            logging.warning("Store Result steps for side %s of match %s remain owed", player, match.token,
                            exc_info=True)
            return frozenset(due)
        unfinished = set()
        for step in due:
            try:
                if not await run(step, owed[step]):
                    unfinished.add(step)
            except Exception:
                logging.warning("Store Result step %s for side %s of match %s remains owed", step, player,
                                match.token, exc_info=True)
                unfinished.add(step)
        try:
            await collection.update_one({"_id": match.id, side: {}}, {"$unset": {side: ""}})
        except PyMongoError:
            logging.warning("Clearing the finished side %s of match %s failed", player, match.token, exc_info=True)
        return frozenset(unfinished)

    async def _finish_stored_result_side(self, match: Match, player: int, *, release_clan: bool = True) -> None:
        await _end_stored_side_message(self.bot, match, player)
        if release_clan:
            # A played Final side keeps its clan Locked for recording replays until a manager frees it.
            await free_clan(match.host_clans[player], expected_thread=str(match.thread), locked=is_final_match(match))
        await remove_helper_task(match.thread, match.participants[player].user_id)
        await autoqueue_completed_match_participants(self.bot, match.token, (match.participants[player].user_id,))

    async def store_match_result_automatically(
            self,
            ctx: ipy.SlashContext,
            match: Match,
            player: int,
            *,
            max_allowed_attacks: HelperScoreAttackLimit = 2,
    ) -> None:
        await result_store.store_match_result_automatically(
            self,
            ctx,
            result_store.AutomaticResultStoreRequest(
                match=match,
                player=player,
                max_allowed_attacks=max_allowed_attacks,
            ),
        )

    async def store_self_result(
            self,
            ctx: ipy.SlashContext,
            match: Match,
            player: int,
    ) -> None:
        await result_store.store_match_result_automatically(
            self,
            ctx,
            result_store.AutomaticResultStoreRequest(
                match=match,
                player=player,
                expected_started_at=match.times[player],
                include_response_result=True,
                submitter_id=str(self.bot.user.id),
            ),
        )

    async def store_self_live_result(self, ctx: ipy.SlashContext, match: Match) -> None:
        await live_result_store.store_live_match_results(self, ctx, match)

    @result_group.subcommand(sub_cmd_name="clear", sub_cmd_description="Clear a player's stored result")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player whose result should be cleared",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1),
        ],
        required=True,
    )
    @acknowledge_privately
    @coordinated_match_message
    async def match_result_clear(self, ctx: ipy.SlashContext, player: int) -> None:
        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if match is None:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use "
                           "this command in a 1v1 thread!", ephemeral=True)
            return
        if not await check_current_match(ctx, match):
            return
        if reason := result_input_error(match):
            await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
            return
        if match.recorded_match_id:
            await ctx.send(f"{ERROR_EMOJI} This match result is already recorded. "
                           "Use `/match resubmit` to correct it.", ephemeral=True)
            return

        is_player = str(ctx.author.id) in {participant.user_id for participant in match.participants}
        if is_player and str(ctx.author.id) != str(match.hosts[player]):
            await ctx.send(f"{ERROR_EMOJI} You cannot clear result as one of the players in the match.",
                           ephemeral=True)
            return

        field = f"participants.{player}.result"
        await match.ensure_submitters()
        write = await update_match(match,
            {**MatchMessageState.capture(match, player).binding_filter(), "result_operation": None,
             "recorded_match_id": None, "final_result_id": None, "final_result_operation": None,
             "final_superseded": {"$ne": True},
             "$or": [{"autowin_winner_id": None}, {"autowin_completed": True}],
             field: list(match.participants[player].result)},
            {"$set": {field: [None] * len(match.final_districts), f"submitters.{player}": None}},
        )
        if not write:
            fresh = await Match.find_one(Match.token == match.token)
            reason = result_input_error(fresh) if fresh else None
            await ctx.send(f"{ERROR_EMOJI} {reason or 'The match changed. Check the current result before retrying.'}",
                           ephemeral=True)
            return
        await ctx.send(f"{SUCCESS_EMOJI} Cleared <@{match.participants[player].user_id}>'s result.", ephemeral=True)

    @result_group.subcommand(sub_cmd_name="autostore", sub_cmd_description="Store a player's result with Helper")
    @ipy.max_concurrency(CHANNEL_USER_CONCURRENCY_BUCKET, 1)
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="player",
        description="The player to store result for",
        opt_type=ipy.OptionType.INTEGER,
        choices=[
            ipy.SlashCommandChoice(name="Player 1", value=0),
            ipy.SlashCommandChoice(name="Player 2", value=1),
        ],
        required=True,
    )
    @ipy.slash_option(
        name="detection_type",
        description="How Helper should detect the result",
        opt_type=ipy.OptionType.STRING,
        choices=[
            ipy.SlashCommandChoice(name="Strict", value="Strict"),
            ipy.SlashCommandChoice(name="Relaxed", value="Relaxed"),
        ],
        required=False,
    )
    async def match_result_autostore(
            self,
            ctx: ipy.SlashContext,
            player: int,
            detection_type: ResultDetectionType = "Strict",
    ) -> None:
        await ctx.defer(ephemeral=True)
        match = await Match.find_one(Match.thread == str(ctx.channel.id))
        if match is None:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to fetch a valid match, please make sure to use this command in a 1v1 thread!",
                ephemeral=True,
            )
            return
        if not await check_current_match(ctx, match):
            return
        if str(ctx.author.id) == str(match.participants[player].user_id):
            await ctx.send(
                f"{ERROR_EMOJI} You cannot store your own result with this command. "
                "Please use `/self store result` instead.",
                ephemeral=True,
            )
            return
        if not match.is_war:
            await ctx.send(f"{ERROR_EMOJI} This match is not available for automatic result storage.", ephemeral=True)
            return
        if not match.times[player]:
            await ctx.send(f"{ERROR_EMOJI} This war match has not started yet.", ephemeral=True)
            return
        if not match.host_clans[player]:
            await ctx.send(f"{ERROR_EMOJI} This war match does not have a helper clan yet.", ephemeral=True)
            return
        if len(match.final_districts) not in {3, 7} or not all(match.final_districts):
            await ctx.send(f"{ERROR_EMOJI} This match does not have three final districts yet.", ephemeral=True)
            return
        match detection_type:
            case "Strict":
                max_allowed_attacks = 2
            case "Relaxed":
                max_allowed_attacks = -2
            case unexpected:
                assert_never(unexpected)
        await self.store_match_result_automatically(
            ctx,
            match,
            player,
            max_allowed_attacks=max_allowed_attacks,
        )
