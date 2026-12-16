"""Resume cleanup only after Discord has confirmed deletion of the thread."""
import asyncio
from collections.abc import Collection
import logging
from dataclasses import dataclass
from weakref import WeakValueDictionary

import anyio
import interactions as ipy
from pymongo.errors import PyMongoError

from elo_bot.config.emojis import ERROR_EMOJI, LOADING_EMOJI
from elo_bot.core.finals import is_final_match
from elo_bot.db import Match
from elo_bot.db.thread_cleanup_models import DeletedThreadCleanup
from elo_bot.discord.interactions import confirm_prompt
from elo_bot.features.base_store.preparation import BASE_STORE_RESERVATION_LOCK
from elo_bot.features.base_store.storage import clear_match_base_stores
from elo_bot.features.hosting.practice_retry import release_practice_retries_for_thread
from elo_bot.features.hosting.sequential.service import close_runs_for_thread
from elo_bot.features.hosting.war.result_store import RESULT_FINALIZATION_LOCKS
from elo_bot.features.matches.cleanup import (
    delete_unreserved_match, has_pending_match_operation, has_reserved_match_slots,
)
from elo_bot.features.matches.resources import free_clan, remove_helper_task, resource_clan_owned_by

_CLEANUP_LOCKS: WeakValueDictionary[str, anyio.Lock] = WeakValueDictionary()


@dataclass(frozen=True, slots=True)
class DeletedThreadEffects:
    thread_id: str
    journal: DeletedThreadCleanup | None


async def delete_thread_after_confirmation(
        bot: ipy.Client, ctx: ipy.InteractionContext, *, roles: Collection[int] = (),
) -> None:
    """Delete the thread `ctx` was used in once the user confirms; blockers and the countdown edit the prompt.

    `roles` allowed a component's click; Confirm must still carry them (see `confirm_prompt`).
    """
    used = await confirm_prompt(
        ctx, "Are you sure that you would like to **delete** the thread? If the match is not finished, deleting it "
             "will invalidate the match.\n\n*Note: you cannot undo this action.*", roles=roles,
    )
    if used is None:
        return
    thread = ctx.channel
    match = await Match.find_one(Match.thread == str(thread.id))
    lock_key = match.token if match else f"thread:{thread.id}"
    async with RESULT_FINALIZATION_LOCKS.setdefault(lock_key, anyio.Lock()):
        match = await Match.find_one(Match.thread == str(thread.id))
        if match and has_pending_match_operation(match):
            await used.edit_origin(content=f"{ERROR_EMOJI} A result or auto-win submission is unfinished. "
                                           "Complete it before deleting this thread.", components=[])
            return
        if match and has_reserved_match_slots(match):
            await used.edit_origin(content=f"{ERROR_EMOJI} This match still has reserved bases. "
                                           "Finish the match or use Undo before deleting this thread.", components=[])
            return
        await used.edit_origin(content=f"{LOADING_EMOJI} The thread will be deleted in 5 seconds.", components=[])
        await asyncio.sleep(5)
        async with BASE_STORE_RESERVATION_LOCK:
            match = await Match.find_one(Match.thread == str(thread.id))
            if match and (has_pending_match_operation(match) or has_reserved_match_slots(match)):
                # The countdown already answered this click, so its prompt is edited as the original response.
                await used.edit(
                    "@original",
                    content=f"{ERROR_EMOJI} This match now has reserved bases or an unfinished submission. "
                            "Finish the match, or use Undo for its reservation, before deleting this thread.",
                    components=[],
                )
                return
            await thread.delete(reason=f"Deleted by: {ctx.author} ({ctx.author.id})")
            effects = await prepare_deleted_thread_locked(bot, str(match.thread)) if match else None
    await finish_deleted_thread(effects)


async def reconcile_deleted_thread(bot: ipy.Client, thread_id: str) -> None:
    try:
        async with BASE_STORE_RESERVATION_LOCK:
            effects = await prepare_deleted_thread_locked(bot, thread_id)
    except (PyMongoError, ipy.errors.HTTPException):
        logging.exception("Deleted match thread %s cleanup remains pending", thread_id)
        return
    await finish_deleted_thread(effects)


async def prepare_deleted_thread_locked(bot: ipy.Client, thread_id: str) -> DeletedThreadEffects | None:
    """Release local reservations and check the Match CAS without unlocking after Discord deletion."""
    match = await Match.find_one({"thread": thread_id})
    if match is None:
        return None
    if has_reserved_match_slots(match):
        await clear_match_base_stores(match, reset_stored_flags=True, bot=bot, reason="thread_deleted")
    if has_pending_match_operation(match):
        # An unfinished result keeps the Match record, but must not keep its slots or remote job.
        return DeletedThreadEffects(thread_id, None) if is_final_match(match) else None
    plan = await _remember_cleanup(match)
    if not await delete_unreserved_match(match):
        logging.warning("Match %s changed before deleted-thread cleanup could finish", match.token)
        return None
    return DeletedThreadEffects(thread_id, plan)


async def finish_deleted_thread(effects: DeletedThreadEffects | None) -> None:
    if effects is None:
        return
    async with _CLEANUP_LOCKS.setdefault(effects.thread_id, anyio.Lock()):
        try:
            if effects.journal is None:
                await close_runs_for_thread(effects.thread_id)
            else:
                await _finish_cleanup(effects.journal)
        except (PyMongoError, ipy.errors.HTTPException):
            logging.exception("Deleted match thread %s cleanup remains pending", effects.thread_id)


async def _remember_cleanup(match: Match) -> DeletedThreadCleanup:
    clan_tags = match.host_clans if match.is_war else match.host_clans[:1]
    plan = DeletedThreadCleanup.model_construct(
        id=match.id, thread_id=str(match.thread), is_final=is_final_match(match),
        clan_tags=list(dict.fromkeys(tag for tag in clan_tags if tag)),
        player_ids=[participant.user_id for participant in match.participants],
    )
    await DeletedThreadCleanup.get_pymongo_collection().update_one(
        {"_id": match.id}, {"$set": plan.model_dump(exclude={"id"})}, upsert=True,
    )
    return plan


async def _finish_cleanup(plan: DeletedThreadCleanup) -> None:
    # Never perform Helper network work while holding the global reservation lock.
    if plan.is_final and not await close_runs_for_thread(plan.thread_id):
        return
    clans_pending = False
    for tag in plan.clan_tags:
        released = await free_clan(tag, expected_thread=plan.thread_id)
        if not released and await resource_clan_owned_by(tag, plan.thread_id):
            clans_pending = True
    await release_practice_retries_for_thread(plan.thread_id)
    for player_id in plan.player_ids:
        await remove_helper_task(plan.thread_id, player_id)
    if clans_pending:
        return
    await DeletedThreadCleanup.get_pymongo_collection().delete_one({"_id": plan.id})


async def resume_deleted_thread_effects() -> None:
    try:
        pending = await DeletedThreadCleanup.find_all().to_list()
    except PyMongoError:
        logging.exception("Unable to read pending deleted-thread cleanup")
        return
    for plan in pending:
        async with _CLEANUP_LOCKS.setdefault(plan.thread_id, anyio.Lock()):
            try:
                # A recorded plan is not proof the guard allowed deletion.
                if await Match.find_one({"_id": plan.id}) is None:
                    await _finish_cleanup(plan)
            except (PyMongoError, ipy.errors.HTTPException):
                logging.exception("Deleted match thread %s cleanup remains pending", plan.thread_id)
