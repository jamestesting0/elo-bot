import logging

import interactions as ipy
from pydantic import JsonValue
from pymongo.errors import PyMongoError

from elo_bot.features.base_store.channel_context import ScheduledBaseStoreContext
from elo_bot.features.base_store.clan_lookup import get_publication_clan
from elo_bot.features.base_store.live_preparation import live_storage_error, prepare_live_storage
from elo_bot.features.base_store.live_publication import publish_live_storage
from elo_bot.features.base_store.models import BaseStorePreparationFailure, BaseStorePresentationRequest, BaseStoreRuntime
from elo_bot.features.base_store.preparation import BASE_STORE_RESERVATION_LOCK
from elo_bot.features.base_store.presentation import format_opponent_bases, host_clan_name
from elo_bot.features.base_store.publication import mark_store_unavailable
from elo_bot.features.base_store.schedule_clan import show_stored_host_clan
from elo_bot.features.hosting.live.live_reservations import LiveStartReservations
import elo_bot.features.hosting.live.live_start as live_start
from elo_bot.integrations.helper_api import HelperJobCreateRejected, HelperStoreBasesPayload
from elo_bot.features.hosting.war.helper_base_store import store_bases_interactively
from elo_bot.features.hosting.war.helper_base_store_availability import confirm_store_bases_availability
from elo_bot.features.hosting.war.stored_bases import HelperStoredBaseTerminalJob, store_bases, stored_base_failure_reason
from elo_bot.features.base_store.live import live_base_snapshot_filter, live_pair_ready, live_stores
from elo_bot.config.game import BASE_STORE_SLOTS, HOST_CLAN_CHOICES
from elo_bot.config.emojis import ERROR_EMOJI, LOADING_EMOJI, SUCCESS_EMOJI
from elo_bot.discord.mentions import mention_user
from elo_bot.db import Match

MATCH_CHANGED = "The match changed while the bases were being stored."


async def _restore_live_storage(
        runtime: BaseStoreRuntime,
        ctx: ipy.SlashContext,
        source: Match,
        *,
        helper_id: str | None,
        manual: bool,
) -> None:
    leases = []
    try:
        for index in (0, 1):
            lease = await runtime._base_store_try_reserve_side(str(source.token), index)
            if lease is None:
                await ctx.send(f"{ERROR_EMOJI} A stored-base action is already in progress.", ephemeral=True)
                return
            leases.append(lease)
        if await publish_live_storage(runtime, ctx, source, helper_id=helper_id, manual=manual):
            reservation_id = live_stores(source)[0][1].reservation_id
            restored = reservation_id and live_pair_ready(source, reservation_id)
            await ctx.send(
                f"{SUCCESS_EMOJI} Live stored-base controls were restored." if restored
                else (
                    f"{ERROR_EMOJI} Base storage is incomplete. The slots remain reserved; "
                    "use Undo before retrying."
                ),
                ephemeral=True,
            )
    finally:
        for lease in reversed(leases):
            lease.release()


async def _pair_clan(runtime: BaseStoreRuntime, source: Match, clan_tag: str | None) -> str | BaseStorePreparationFailure:
    """Use the requested clan, else the scheduled host clan, else the first clan with both slots free."""
    slots = await runtime._base_store_sync_slots()
    if clan_tag:
        name = host_clan_name(clan_tag)
        if not all(slot in slots.get(clan_tag, []) for slot in BASE_STORE_SLOTS):
            return BaseStorePreparationFailure(f"{ERROR_EMOJI} **{name}** does not have both base slots free.")
        if not await runtime._base_store_is_clan_available(clan_tag):
            return BaseStorePreparationFailure(f"{ERROR_EMOJI} **{name}** is currently occupied.")
        return clan_tag
    tags = sorted((str(choice.value) for choice in HOST_CLAN_CHOICES),
                  key=lambda tag: tag != source.scheduled_host_clans[0])
    for tag in tags:
        if all(slot in slots.get(tag, []) for slot in BASE_STORE_SLOTS) and await runtime._base_store_is_clan_available(tag):
            return tag
    return BaseStorePreparationFailure(f"{ERROR_EMOJI} There is no available helper clan with both base slots free.")


def _pair_query(prepared: Match) -> dict[str, JsonValue]:
    query = {"_id": prepared.id, "thread": prepared.thread,
             "times": list(prepared.times), "hosts": list(prepared.hosts),
             "final_districts": list(prepared.final_districts), **live_base_snapshot_filter(prepared)}
    for side in (0, 1):
        query.update(prepared.base_store_filter(side))
    return query


async def _mark_ready(prepared: Match, index: int) -> bool:
    async with BASE_STORE_RESERVATION_LOCK:
        write = await prepared.get_pymongo_collection().update_one(
            _pair_query(prepared), {"$set": {f"participants.{index}.base_store.ready": True}},
        )
        if write.matched_count != 1:
            return False
        prepared.participants[index].base_store.ready = True
        prepared._sync_base_store_state(index)
    return True


async def _release_unstored_pair(runtime: BaseStoreRuntime, prepared: Match) -> bool:
    reservation_id = prepared.participants[0].base_store.reservation_id
    async with BASE_STORE_RESERVATION_LOCK:
        for index in (0, 1):
            current = await Match.find_one({"_id": prepared.id})
            if current is None or index not in [side for side, _ in live_stores(current, reservation_id)]:
                return False
            if not await runtime._base_store_clear_participant(current, index, reset_stored_flag=True, reason="undone"):
                return False
    return True


async def _attach_pending_message(ctx: ScheduledBaseStoreContext, prepared: Match) -> bool:
    guild = ctx.channel.guild
    names = [mention_user(await guild.fetch_member(participant.user_id), participant.user_id)
             for participant in prepared.participants[:2]]
    pending = await ctx.channel.send(embed=ipy.Embed(title="**Base Storage**", description=(
        f"Automatically storing bases for {names[0]} and {names[1]} before raid weekend."
    )), components=[])
    for index in (0, 1):
        if not await prepared.attach_base_store_message(index, int(pending.id), ready=False):
            await mark_store_unavailable(pending)
            await ctx.send(f"{ERROR_EMOJI} The slot reservation changed. No Helper storage was requested.")
            return False
    return True


async def store_self_live_bases(
        runtime: BaseStoreRuntime,
        ctx: ipy.SlashContext | ScheduledBaseStoreContext,
        source: Match,
        *,
        clan_tag: str | None = None,
        helper_id: str | None = None,
        raid_autostore: bool = False,
) -> None:
    """Store both players' bases with Helper in one clan: Slot 1 for Player 1 and Slot 2 for Player 2."""
    if live_stores(source):
        if not raid_autostore:
            await _restore_live_storage(runtime, ctx, source, helper_id=helper_id, manual=False)
        return
    if reason := live_storage_error(source):
        await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
        return
    loading = None
    if not raid_autostore:
        if not await confirm_store_bases_availability(runtime, ctx):
            return
        loading = await ctx.send(f"{LOADING_EMOJI} Storing both players' bases…", ephemeral=True)

    async def respond(content: str) -> None:
        # The outcome replaces "Storing both players' bases…" so that message never looks unfinished.
        if loading is None:
            await ctx.send(content, ephemeral=True)
        else:
            await ctx.edit(loading, content=content)
    pair_clan = await _pair_clan(runtime, source, clan_tag)
    if isinstance(pair_clan, BaseStorePreparationFailure):
        await respond(pair_clan.message)
        return
    reservations = await live_start.reserve_live_start(str(source.token), pair_clan)
    if not isinstance(reservations, LiveStartReservations):
        await respond(f"{ERROR_EMOJI} The match or its helper clan is already in use. Please try again.")
        return
    try:
        prepared = await prepare_live_storage(runtime, source, pair_clan)
        if isinstance(prepared, BaseStorePreparationFailure):
            await respond(prepared.message)
            return
        await runtime._base_store_sync_slots(pair_clan)
        if raid_autostore and not await _attach_pending_message(ctx, prepared):
            return
        failure = None
        for index in (0, 1):
            async with BASE_STORE_RESERVATION_LOCK:
                if await Match.find_one(_pair_query(prepared)) is None:
                    failure = MATCH_CHANGED
                    break
            payload = HelperStoreBasesPayload(
                host_clan_tag=pair_clan, slot=index + 1,
                base_links=[base.link for base in prepared.participants[1 - index].bases if base],
            )
            outcome = (await store_bases(runtime, str(runtime.bot.user.id), payload) if raid_autostore
                       else await store_bases_interactively(runtime, ctx, payload))
            if not isinstance(outcome, HelperStoredBaseTerminalJob) or outcome.status != "succeeded":
                failure = stored_base_failure_reason(outcome)
                # A refused first job stored nothing, so the slots this attempt reserved can be freed now.
                if (index == 0 and isinstance(outcome, HelperJobCreateRejected)
                        and await _release_unstored_pair(runtime, prepared)):
                    await respond(f"{ERROR_EMOJI} {failure} No bases were stored, and both slots were released.")
                    return
                break
            if not await _mark_ready(prepared, index):
                failure = MATCH_CHANGED
                break
        if await publish_live_storage(runtime, ctx, prepared, helper_id=helper_id):
            await respond(
                f"{SUCCESS_EMOJI} Both players' bases were stored successfully." if failure is None
                else f"{ERROR_EMOJI} {failure} The slots remain reserved; use Undo before retrying."
            )
            sides = (0, 1) if prepared.is_war else (0,)
            if failure is None and any(source.scheduled_host_clans[side] != pair_clan for side in sides):
                await show_stored_host_clan(ctx, runtime.coc_client, prepared, sides, pair_clan)
    except (ipy.errors.HTTPException, PyMongoError):
        logging.exception("Paired base storage could not be completed for match %s", source.token)
        await respond(f"{ERROR_EMOJI} Base storage could not be confirmed. No reservations were released. "
                      "Run the same store command again to recover its controls.")
    finally:
        reservations.release()


async def reserve_live_bases_manually(
        runtime: BaseStoreRuntime,
        ctx: ipy.SlashContext,
        source: Match,
        *,
        clan_tag: str | None,
        helper_id: str,
) -> None:
    """Reserve Slot 1 for Player 1 and Slot 2 for Player 2 in one clan for a helper to store by hand."""
    if live_stores(source):
        await _restore_live_storage(runtime, ctx, source, helper_id=helper_id, manual=True)
        return
    if reason := live_storage_error(source):
        await ctx.send(f"{ERROR_EMOJI} {reason}", ephemeral=True)
        return
    pair_clan = await _pair_clan(runtime, source, clan_tag)
    if isinstance(pair_clan, BaseStorePreparationFailure):
        await ctx.send(pair_clan.message, ephemeral=True)
        return
    reservations = await live_start.reserve_live_start(str(source.token), pair_clan)
    if not isinstance(reservations, LiveStartReservations):
        await ctx.send(f"{ERROR_EMOJI} The match or its helper clan is already in use. Please try again.", ephemeral=True)
        return
    try:
        prepared = await prepare_live_storage(runtime, source, pair_clan)
        if isinstance(prepared, BaseStorePreparationFailure):
            await ctx.send(prepared.message, ephemeral=True)
            return
        await runtime._base_store_sync_slots(pair_clan)
        ready = await _mark_ready(prepared, 0) and await _mark_ready(prepared, 1)
        if not await publish_live_storage(runtime, ctx, prepared, helper_id=helper_id, manual=True):
            return
        if not ready:
            await ctx.send(f"{ERROR_EMOJI} The slot reservation changed. Use Undo before retrying.", ephemeral=True)
            return
        clan = await get_publication_clan(runtime.coc_client, pair_clan)
        sections = []
        for index, participant in enumerate(prepared.participants[:2]):
            opponent_id = prepared.participants[1 - index].user_id
            bases = format_opponent_bases(BaseStorePresentationRequest(
                match=prepared, player=index, helper_id=helper_id, clan=clan,
            ))
            sections.append(f"**{BASE_STORE_SLOTS[index]} · <@{opponent_id}>'s Bases** "
                            f"(attacked by <@{participant.user_id}>)\n{bases}")
        await ctx.send(
            f"Please store the bases in **{clan.name}**.\n\n" + "\n\n".join(sections),
            suppress_embeds=True, ephemeral=True,
        )
        sides = (0, 1) if prepared.is_war else (0,)
        if any(source.scheduled_host_clans[side] != pair_clan for side in sides):
            await show_stored_host_clan(ctx, runtime.coc_client, prepared, sides, pair_clan)
    except (ipy.errors.HTTPException, PyMongoError):
        logging.exception("Manual paired base storage could not be completed for match %s", source.token)
        await ctx.send(f"{ERROR_EMOJI} Base storage could not be confirmed. No reservations were released. "
                       "Run the same store command again to recover its controls.", ephemeral=True)
    finally:
        reservations.release()
