import logging
import random

import coc
import interactions as ipy
from interactions.client.const import EMBED_MAX_DESC_LENGTH, EMBED_TOTAL_MAX
from pymongo.errors import PyMongoError

from elo_bot.features.base_store.channel_context import ScheduledBaseStoreContext
from elo_bot.features.base_store.models import BaseStoreRuntime, SelfBaseStoreRequest
from elo_bot.features.base_store.preparation import BASE_STORE_RESERVATION_LOCK
from elo_bot.features.base_store.live import live_stores
from elo_bot.features.base_store.live_service import store_self_live_bases
from elo_bot.features.base_store.raid_policy import raid_pair_skip_reason, raid_storage_skip_reason, select_storage_slot
from elo_bot.features.base_store.self_service import store_self_bases
from elo_bot.features.matches.timing import awaiting_scheduled_start
from elo_bot.discord.embeds import embed_color
from elo_bot.config.emojis import ERROR_EMOJI
from elo_bot.config.game import BASE_STORE_SLOTS, HOST_CLAN_CHOICES
from elo_bot.config.ids import RAID_AUTOSTORE_LOGS_CHANNEL
from elo_bot.db import Match


async def store_before_raid_weekend(runtime: BaseStoreRuntime) -> None:
    lines: list[str] = []
    try:
        await _store_before_raid_weekend(runtime, lines)
    finally:
        await _send_run_log(runtime.bot, lines)


def _raid_priority(match: Match) -> tuple[bool, int, int]:
    """Scheduled matches go first, earliest start first; Discord snowflakes then sort threads by creation time."""
    scheduled = [match.times[side] for side in (0, 1) if awaiting_scheduled_start(match, side)]
    return not scheduled, min(scheduled, default=0), int(match.thread)


def _has_pair_clan(slots: dict[str, list[str]]) -> bool:
    return any(all(slot in slots.get(str(choice.value), []) for slot in BASE_STORE_SLOTS)
               for choice in HOST_CLAN_CHOICES)


async def _store_before_raid_weekend(runtime: BaseStoreRuntime, lines: list[str]) -> None:
    matches = await Match.find({"thread": {"$ne": None}}).to_list()
    lines.append(f"Checked **{len(matches)}** match(es) with a match thread.")
    for match in sorted(matches, key=_raid_priority):
        pair = not match.is_war and awaiting_scheduled_start(match, 0)
        players = []
        if pair:
            if (reason := raid_pair_skip_reason(match)) is not None:
                if reason != "already started":
                    lines.append(f"Skipped <#{match.thread}>: {reason}.")
                continue
        else:
            for player in (0, 1):
                if (reason := raid_storage_skip_reason(match, player)) is None:
                    players.append(player)
                elif reason != "already started":
                    lines.append(f"Skipped <#{match.thread}> side {player + 1}: {reason}.")
            if not players:
                continue
        random.shuffle(players)
        try:
            thread = await runtime.bot.fetch_channel(int(match.thread))
            if thread is None:
                lines.append(f"Skipped <#{match.thread}>: thread not found.")
                continue
            ctx = ScheduledBaseStoreContext(runtime.bot, thread)
        except (ipy.errors.HTTPException, coc.ClashOfClansException, PyMongoError):
            logging.exception("Unable to open scheduled raid base storage for match %s", match.token)
            lines.append(f"{ERROR_EMOJI} Could not open <#{match.thread}>.")
            continue
        if pair:
            try:
                async with BASE_STORE_RESERVATION_LOCK:
                    has_pair_clan = _has_pair_clan(await runtime._base_store_sync_slots())
                if not has_pair_clan:
                    lines.append(f"Skipped <#{match.thread}>: no clan has both base slots free.")
                    continue
                await store_self_live_bases(runtime, ctx, match, raid_autostore=True)
            except (ipy.errors.HTTPException, coc.ClashOfClansException, PyMongoError):
                logging.exception("Scheduled raid pair storage failed for match %s", match.token)
                lines.append(f"{ERROR_EMOJI} <#{match.thread}>: storage could not be confirmed.")
                await _report_failure(ctx, match, "both players")
                continue
            lines.append(await _pair_line(match))
            continue
        for player in players:
            try:
                async with BASE_STORE_RESERVATION_LOCK:
                    slots = await runtime._base_store_sync_slots()
                    if awaiting_scheduled_start(match, player):
                        if select_storage_slot(match, player, slots, raid=True) is None:
                            lines.append(f"Skipped <#{match.thread}> side {player + 1}: no free slot.")
                            continue
                    else:
                        free_slots = [slots.get(str(choice.value), []) for choice in HOST_CLAN_CHOICES]
                        if sum(len(available) for available in free_slots) <= 2 or sum(map(bool, free_slots)) < 2:
                            lines.append(
                                f"Stopped: {sum(map(len, free_slots))} free slot(s) in "
                                f"{sum(map(bool, free_slots))} clan(s); 2 slots in 2 clans are kept free."
                            )
                            return
                await store_self_bases(
                    runtime, ctx, SelfBaseStoreRequest(match, player, raid_autostore=True),
                )
            except (ipy.errors.HTTPException, coc.ClashOfClansException, PyMongoError):
                logging.exception("Scheduled raid base storage failed for match %s, side %s", match.token, player)
                lines.append(f"{ERROR_EMOJI} <#{match.thread}> side {player + 1}: storage could not be confirmed.")
                await _report_failure(ctx, match, f"<@{match.participants[player].user_id}>")
                continue
            lines.append(await _reservation_line(match, player))


async def _report_failure(ctx: ScheduledBaseStoreContext, match: Match, players: str) -> None:
    try:
        await ctx.send(
            f"{ERROR_EMOJI} Automatic base storage could not be confirmed for "
            f"{players}. No reservation was released. Please contact a helper."
        )
    except ipy.errors.HTTPException:
        logging.exception("Unable to report scheduled raid storage failure for match %s", match.token)


async def _pair_line(match: Match) -> str:
    try:
        stored = await Match.find_one({"_id": match.id})
    except PyMongoError:
        logging.exception("Unable to read raid auto-store pair reservation for match %s", match.token)
        return f"{ERROR_EMOJI} <#{match.thread}>: reservations could not be read back."
    stores = live_stores(stored) if stored else []
    if len(stores) != 2:
        return f"{ERROR_EMOJI} <#{match.thread}>: no slot pair reserved, see thread."
    return f"Stored <#{match.thread}> both sides in `{stores[0][1].clan_tag}` Slot 1 and Slot 2."


async def _reservation_line(match: Match, player: int) -> str:
    try:
        stored = await Match.find_one({"_id": match.id})
    except PyMongoError:
        logging.exception("Unable to read raid auto-store reservation for match %s", match.token)
        return f"{ERROR_EMOJI} <#{match.thread}> side {player + 1}: reservation could not be read back."
    store = stored.participants[player].base_store if stored else None
    if store is None:
        return f"{ERROR_EMOJI} <#{match.thread}> side {player + 1}: no slot reserved, see thread."
    return f"Stored <#{match.thread}> side {player + 1} in `{store.clan_tag}` {store.slot}."


async def _send_run_log(bot: ipy.Client, lines: list[str]) -> None:
    title = "**Raid Weekend Auto Store**"
    color = embed_color()
    messages = [[ipy.Embed(title=title, color=color)]]
    message_length = len(title)
    for line in lines or ["No output."]:
        line_length = len(line) + 1
        if message_length + line_length > EMBED_TOTAL_MAX:
            messages.append([ipy.Embed(color=color)])
            message_length = 0

        embed = messages[-1][-1]
        description = embed.description or ""
        if len(description) + line_length > EMBED_MAX_DESC_LENGTH:
            embed = ipy.Embed(color=color)
            messages[-1].append(embed)
            description = ""
        embed.description = f"{description}{line}\n"
        message_length += line_length

    try:
        channel = await bot.fetch_channel(RAID_AUTOSTORE_LOGS_CHANNEL)
        for embeds in messages:
            await channel.send(embeds=embeds)
    except ipy.errors.HTTPException:
        logging.exception("Unable to send raid auto-store log")
