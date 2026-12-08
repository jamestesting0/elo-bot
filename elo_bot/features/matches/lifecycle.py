import asyncio
import copy
import logging
import random
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime
from weakref import WeakValueDictionary

import interactions as ipy
from beanie import Link, PydanticObjectId

from elo_bot.discord.message_edits import edit_channel_message
from elo_bot.config.emojis import CROSS_EMOJI, DISTRICT_EMOJI, IMPORTANT_EMOJI, TICK_EMOJI
from elo_bot.config.game import BASE_SUBMISSION_THRESHOLD
from elo_bot.config.ids import COMMAND_CHANNEL, MATCH_CHANNEL, STAFF_ROLE
from elo_bot.config.presentation import FOOTER_TEXT, ORDINAL_REPRESENTATIONS
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout, BaseLink, Match, Participant, Player, EloFinal
from elo_bot.db.player_models import QueueDistrictSelection
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.modals import ModalSelectLabel
from elo_bot.core.finals import FINAL_SCOUT_WINDOW, FinalError, is_final_match
from elo_bot.features.hosting.self_hosted.invitations import schedule_pairing_grants
from elo_bot.features.matches.base_selection import get_base_quality
from elo_bot.features.matches.cleanup import delete_unreserved_match
from elo_bot.features.matches.thread_messages import (
    ThreadMessageBindingError,
    attach_thread_message,
    find_match_thread_announcement,
)
from elo_bot.features.queue.policy import QUEUE_OPERATION_LOCK
from elo_bot.features.queue.state import remove_matched_queue_attempts
from elo_bot.features.finals.labels import final_player_link, thread_label
from elo_bot.features.tokens.queue_items import finish_district_items, insert_queued_match


def get_district_options(
        wizard_valley_available: bool,
        capital_peak_available: bool,
) -> list[list[str]]:
    district_options = [
        ["Barbarian Camp", "Skeleton Park"],
        ["Balloon Lagoon", "Builder's Workshop", "Golem Quarry"],
        ["Dragon Cliffs", "Goblin Mines"],
    ]
    if wizard_valley_available:
        district_options[0].append("Wizard Valley")
    if capital_peak_available:
        district_options[2].append("Capital Peak")
    return district_options


def _preset_layout_id(preset: BaseLayout | Link | None) -> PydanticObjectId | None:
    """The layout a stored preset names: presets are stored as a copy of the layout, older ones as a reference."""
    if isinstance(preset, Link):
        return preset.ref.id
    return preset.id if preset is not None else None


async def _current_preset_layouts(players: list[Player]) -> dict[PydanticObjectId, BaseLayout]:
    """The presets' layouts as they are now. A deleted layout is absent, so its preset is not used; a renewed or
    edited one gives its current link and expiry rather than the stored copy's."""
    ids = {layout_id for player in players for preset in player.base_presets.values()
           if (layout_id := _preset_layout_id(preset)) is not None}
    if not ids:
        return {}
    return {layout.id: layout for layout in await BaseLayout.find({"_id": {"$in": list(ids)}}).to_list()}

async def send_warnings(bot: ipy.Client, token):
    match = await Match.find_one(Match.token == token)
    thread = await bot.fetch_channel(match.thread)
    await thread.send(f"<@&{STAFF_ROLE}>\n{IMPORTANT_EMOJI} The upcoming match is missing a host! 1v1 helpers "
                      f"please check if you got time for it.")


def build_district_confirmation_modal(
        token: str,
        wizard_valley_available: bool = False,
        capital_peak_available: bool = False,
) -> ipy.Modal:
    district_options = get_district_options(wizard_valley_available, capital_peak_available)
    labels = [
        ModalSelectLabel(
            label=f"Select the {ORDINAL_REPRESENTATIONS[index]} district",
            component=ipy.StringSelectMenu(
                *(ipy.StringSelectOption(label=district, value=district) for district in options),
                custom_id=f"inline_district|{token}|{index}",
            ),
        )
        for index, options in enumerate(district_options)
    ]
    return ipy.Modal(*labels, title="Confirm Match", custom_id=f"confirm_occupied_match_modal|{token}")


async def initiate_match(
        bot: ipy.Client, player1: Player, player2: Player,
        *, on_inserted: Callable[[], Awaitable[None]] | None = None,
        token_attempts: tuple[str | None, str | None] = (None, None),
        queue_selections: tuple[QueueDistrictSelection | None, QueueDistrictSelection | None] = (None, None),
):
    user1 = await bot.fetch_user(player1.user_id)
    user2 = await bot.fetch_user(player2.user_id)

    wizard_valley_available = player1.elo < 1200 and player2.elo < 1200
    capital_peak_available = player1.capital_peak_enabled and player2.capital_peak_enabled
    district_options = get_district_options(wizard_valley_available, capital_peak_available)
    p1_districts = [
        district if district in district_options[index] else None
        for index, district in enumerate(player1.district_presets)
    ]
    p2_districts = [
        district if district in district_options[index] else None
        for index, district in enumerate(player2.district_presets)
    ]
    for player, districts, selection in zip((player1, player2), (p1_districts, p2_districts), queue_selections):
        if selection is not None and selection.confirmed:
            continue
        if player.district_presets[0] == "Wizard Valley" and not wizard_valley_available:
            secondary = player.secondary_district_presets[0]
            districts[0] = secondary if secondary in district_options[0] else random.choice(district_options[0])
        if player.district_presets[2] == "Capital Peak" and not capital_peak_available:
            secondary = player.secondary_district_presets[2]
            districts[2] = secondary if secondary in district_options[2] else random.choice(district_options[2])

    token = secrets.token_hex(8)

    p1 = Participant(user_id=str(user1.id), districts=p1_districts, confirmed=all(p1_districts),
                     matched_elo=player1.elo)
    p2 = Participant(user_id=str(user2.id), districts=p2_districts, confirmed=all(p2_districts),
                     matched_elo=player2.elo)

    for participant, selection in zip((p1, p2), queue_selections):
        if selection is None:
            continue
        participant.queue_attempt_id = selection.attempt_id
        if selection.confirmed or not participant.confirmed:
            participant.districts = [
                district if district in options else random.choice(options) if district else None
                for district, options in zip(selection.districts, district_options)
            ]
            participant.confirmed = selection.confirmed and all(participant.districts)
        participant.queue_districts_locked = selection.confirmed

    primary_base_quality, secondary_base_quality = get_base_quality(player1, player2)

    matched_time = datetime.now().timestamp()
    for participant in (p1, p2):
        if participant.confirmed:
            participant.confirmed_at = matched_time
            participant.confirmation_method = "ready"

    # create and insert a match document
    match = Match(
        token=token,
        token_rewards=True,
        matched_time=matched_time,
        confirmation_tracking=True,
        base_submission=player1.elo >= BASE_SUBMISSION_THRESHOLD and player2.elo >= BASE_SUBMISSION_THRESHOLD,
        primary_base_quality=primary_base_quality,
        secondary_base_quality=secondary_base_quality,
        wizard_valley_available=wizard_valley_available,
        capital_peak_available=capital_peak_available,
        participants=[p1, p2],
    )
    if any(token_attempts) or player1.token_items_active is True or player2.token_items_active is True:
        match.id = PydanticObjectId()
        await insert_queued_match(match, district_options, token_attempts)
    else:
        await match.insert()
    if on_inserted is not None:
        await on_inserted()
    schedule_pairing_grants(bot, match)

    embed = ipy.Embed(
        title="**Match Found**",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color(),
    )

    district_selects = [
        ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=district, value=district) for district in options),
            placeholder=f"{index + 1}️⃣ Select the {ORDINAL_REPRESENTATIONS[index]} district",
            custom_id=f"district_select|{token}|{index}",
        )
        for index, options in enumerate(district_options)
    ]

    cancel_button = ipy.Button(
        style=ipy.ButtonStyle.DANGER,
        label="Cancel",
        custom_id=f"match_cancel|{token}",
        emoji=CROSS_EMOJI,
    )

    confirm_button = ipy.Button(
        style=ipy.ButtonStyle.SUCCESS,
        label="Confirm",
        custom_id=f"match_confirm|{token}",
        emoji=TICK_EMOJI,
    )

    view_opponent_button = ipy.Button(
        style=ipy.ButtonStyle.SECONDARY,
        label="Reveal Opponent",
        custom_id=f"reveal_opponent|{token}",
        emoji="🔍",
    )

    submit_bases_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="Submit Bases",
        custom_id=f"submit_bases|{token}",
        emoji="📥",
    )

    # send DM to each player
    for participant, user in zip([p1, p2], [user1, user2]):
        message = "A match has been found, please read the information on the embed!"

        # build the last action row based on base_submission
        action_buttons = [cancel_button, view_opponent_button]
        if match.base_submission:
            action_buttons.append(submit_bases_button)

        # copy select menus so they don't share state
        components = [
            ipy.ActionRow(copy.deepcopy(district_selects[0])),
            ipy.ActionRow(copy.deepcopy(district_selects[1])),
            ipy.ActionRow(copy.deepcopy(district_selects[2])),
            ipy.ActionRow(*action_buttons),
        ]

        # Mark preset districts if any
        for i, d in enumerate(participant.districts):
            if d:
                components[i].components[0].placeholder = f"✅ {d} (Preset)"
            if participant.queue_districts_locked:
                components[i].components[0].disabled = True

        if participant.confirmed:
            embed.description = (
                "The bot will automatically confirm for your opponent if they do not confirm or cancel within 12 hours."
            )
            embed.fields = [
                ipy.EmbedField(
                    name="__**Instruction**__",
                    value=(
                        "1. Select your preferred districts for the match.\n"
                        "2. Confirm the match by pressing \"Confirm\".\n"
                        "3. Once both players have confirmed the match, "
                        f"a thread will be made in <#{MATCH_CHANNEL}>."
                    ),
                )
            ]
        else:
            components[3] = ipy.ActionRow(cancel_button, confirm_button)
            embed.description = (
                "The bot will automatically confirm for you if you do not confirm or cancel within 12 hours."
            )
            embed.fields = [
                ipy.EmbedField(
                    name="__**Instruction**__",
                    value=(
                        "1. Select your preferred districts for the match.\n"
                        "2. Confirm the match by pressing \"Confirm\".\n"
                        "3. Once both players have confirmed the match, "
                        f"a thread will be made in <#{MATCH_CHANNEL}>."
                    ),
                )
            ]

        try:
            await user.send(message, embed=embed, components=components)
        except ipy.errors.Forbidden:
            command_channel = await bot.fetch_channel(COMMAND_CHANNEL)
            await command_channel.send(
                f"{user.mention}\n{message}\n\n"
                "*This message is sent here, because you have disabled direct messages.*",
                embed=embed,
                components=components,
            )

    # Auto-confirm if both participants already confirmed
    if p1.confirmed and p2.confirmed:
        try:
            await confirm_match(bot, match.token)
        except Exception:  # noqa: BROAD_EXCEPT_OK - the match is committed and the sweep retries publication
            logging.exception("Match %s is confirmed but its thread publication is incomplete", match.token)


async def cancel_match(bot: ipy.Client, token):
    async with QUEUE_OPERATION_LOCK:
        match = await Match.find_one(Match.token == token)
        if not match or any(participant.confirmed for participant in match.participants):
            return
        await remove_matched_queue_attempts(match)
        if not await delete_unreserved_match(match, pre_thread=True, missing_ok=False):
            return
    player1 = await bot.fetch_user(match.participants[0].user_id)
    player2 = await bot.fetch_user(match.participants[1].user_id)

    try:
        await player1.send(f"{IMPORTANT_EMOJI} Your match against {player2.mention} has been cancelled. This is "
                           f"either due to both of you not confirming for more than 12 hours or the match failed to "
                           f"initiate due to some unknown bug.")
    except ipy.errors.Forbidden:
        pass

    try:
        await player2.send(f"{IMPORTANT_EMOJI} Your match against {player1.mention} has been cancelled. This is "
                           f"either due to both of you not confirming for more than 12 hours or the match failed to "
                           f"initiate due to some unknown bug.")
    except ipy.errors.Forbidden:
        pass


# per-token locks to prevent concurrent confirm_match calls on the same match
_confirm_match_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


class MatchChannelUnavailable(RuntimeError):
    """A channel lookup returned no channel without confirming its deletion."""


class MatchPlayerUnavailable(RuntimeError):
    """A participant has no player record, so its base presets cannot be loaded."""


class DuplicateSetupThreads(RuntimeError):
    """After removing copies, the chosen setup thread is not the only one left, so the match stays unpublished."""



def _final_thread_marker(match: Match) -> str:
    # The physical Match ID never repeats across Final attempts.
    return f"🟡 Final setup · {match.id}"


def _match_thread_marker(match: Match) -> str:
    # A setup name unique to this match lets a retry find a thread whose creation reply was lost.
    return f"🟡 Match setup · {match.id}"


async def _marked_threads(bot: ipy.Client, channel: ipy.GuildText, marker: str) -> list[ipy.GuildPrivateThread]:
    threads = (await channel.fetch_active_threads()).threads
    return [thread for thread in threads if thread.type == ipy.ChannelType.GUILD_PRIVATE_THREAD
            and thread.parent_id == channel.id and thread.owner_id == bot.user.id and thread.name == marker]


async def _create_or_recover_final_thread(bot: ipy.Client, channel: ipy.GuildText,
                                          match: Match) -> ipy.GuildPrivateThread:
    claim = {"_id": match.id, "thread": None, "final_superseded": False,
             "final_thread_creation_claimed": True}
    collection = match.get_pymongo_collection()

    async def recover() -> ipy.GuildPrivateThread | None:
        existing = await _marked_threads(bot, channel, _final_thread_marker(match))
        if len(existing) > 1:
            raise FinalError("More than one matching setup thread exists. A manager must resolve this pairing.")
        return existing[0] if existing else None

    if match.final_thread_creation_claimed:
        thread = await recover()
        if thread is None:
            raise FinalError("Thread creation is unconfirmed. Verify its outcome before another attempt.")
        return thread

    claimed = await collection.update_one({**claim, "final_thread_creation_claimed": False},
                                          {"$set": {"final_thread_creation_claimed": True}})
    if not claimed.matched_count:
        raise ThreadMessageBindingError(match.token)
    try:
        thread = await channel.create_private_thread(
            name=_final_thread_marker(match), invitable=False,
            auto_archive_duration=ipy.AutoArchiveDuration.ONE_WEEK,
        )
    except (ipy.errors.Forbidden, ipy.errors.NotFound):
        # A refused POST is retryable. Check for a committed thread first: the SDK can
        # have retried an earlier transport/server error before returning this refusal.
        thread = await recover()
        if thread is None:
            await collection.update_one(claim, {"$set": {"final_thread_creation_claimed": False}})
            raise
    if thread is None:
        raise FinalError("Discord did not confirm thread creation. Retry to look for the existing thread.")
    return thread


async def confirm_match(bot: ipy.Client, token: str) -> str:
    async with _confirm_match_locks.setdefault(token, asyncio.Lock()):
        match = await Match.find_one(Match.token == token)
        if not match:
            raise ValueError(f"No match found with token={token}")

        if match.thread:
            if (any(match.times) or any(match.old_msgs) or match.is_autowin
                    or any(any(participant.result) for participant in match.participants)):
                return str(match.thread)
            thread = await bot.fetch_channel(match.thread)
            if thread is None:
                raise MatchChannelUnavailable(f"Match {token} thread {match.thread} is unavailable")
            msg = await find_match_thread_announcement(thread, match, bot.user.id)
            if msg is not None:
                if match.thread_message_id != int(msg.id) and not await attach_thread_message(match, int(msg.id)):
                    raise ThreadMessageBindingError(token)
                if f"<@&{STAFF_ROLE}>" not in msg.content:
                    await edit_channel_message(msg, content=f"{msg.content}\n<@&{STAFF_ROLE}>")
                if not msg.pinned:
                    await msg.pin()
                return str(match.thread)
        else:
            channel = await bot.fetch_channel(match.routing_channel_id if is_final_match(match)
                                             else MATCH_CHANNEL)
            if channel is None:
                raise MatchChannelUnavailable(f"Match {token} parent channel is unavailable")

        # fetch players from participants
        p1, p2 = match.participants
        player1 = await bot.fetch_user(int(p1.user_id))
        player2 = await bot.fetch_user(int(p2.user_id))
        final = None
        final_title = None
        if is_final_match(match):
            final = await EloFinal.get(PydanticObjectId(match.final_id))
            final_title = (thread_label(final, match.final_node_id, (player1, player2)),
                           f"**Season {final.season_number} Final · {match.final_node_id}**")

        thread_name = ("🟡 " + final_title[0] if final_title else f"🟡 {player1} vs. {player2}").replace("@", "")[:100]
        if not match.thread:
            # Load presets before creating the thread: a failure afterwards would leave a thread with no saved ID.
            preset_players: list[Player] = []
            if match.base_submission:
                for participant in match.participants:
                    player = await Player.find_one(Player.user_id == participant.user_id)
                    if player is None:
                        raise MatchPlayerUnavailable(f"Match {token} participant {participant.user_id} has no player")
                    preset_players.append(player)
            preset_layouts = await _current_preset_layouts(preset_players)

            if final_title:
                thread = await _create_or_recover_final_thread(bot, channel, match)
            else:
                marker = _match_thread_marker(match)
                marked = await _marked_threads(bot, channel, marker)
                if not marked:
                    created = await channel.create_private_thread(
                        name=marker, invitable=False, auto_archive_duration=ipy.AutoArchiveDuration.ONE_WEEK,
                    )
                    # The SDK retries server errors inside that call, so one call can create more than one thread.
                    marked = await _marked_threads(bot, channel, marker) or [created]
                thread, *extras = sorted(marked, key=lambda candidate: int(candidate.id))
                # The marker carries this threadless match's ID, so the copies are unbound. Any failure leaves the
                # match unpublished; the next attempt finds the same threads and retries.
                for extra in extras:
                    try:
                        await extra.delete()
                    except ipy.errors.NotFound:
                        pass
                # interactions.py can return normally after exhausting its retries, so confirm that exactly the
                # chosen thread is left; if it vanished too, the next attempt starts over.
                if extras and {int(other.id) for other in await _marked_threads(bot, channel, marker)} != {int(thread.id)}:
                    raise DuplicateSetupThreads(f"Match {token}'s setup threads are not settled")

            # randomly assign districts from participants
            seed = random.choice([
                [0, 0, 1], [0, 1, 1], [0, 1, 0],
                [1, 0, 0], [1, 0, 1], [1, 1, 0],
            ])
            matched_players = [p1, p2]

            district1 = matched_players[seed[0]].districts[0]
            district2 = matched_players[seed[1]].districts[1]
            district3 = matched_players[seed[2]].districts[2]

            if not is_final_match(match):
                match.final_districts = [district1, district2, district3]
                for group, district in match.token_districts.items():
                    match.final_districts[int(group)] = district
            match.thread = str(thread.id)

            # only load preset bases when base submission is enabled
            if match.base_submission:
                for participant, player in zip(match.participants, preset_players):
                    # for each assigned district, check if a valid preset base exists
                    new_bases = []
                    for district in match.final_districts:
                        base = preset_layouts.get(_preset_layout_id(player.base_presets.get(district)))
                        if (
                                base
                                and base.expiration_date
                                and base.expiration_date >= datetime.now().timestamp()
                        ):
                            new_bases.append(
                                BaseLink(
                                    link=base.link,
                                    image=base.image_url,
                                    expiration_date=base.expiration_date,
                                )
                            )
                        else:
                            new_bases.append(None)

                    participant.bases = new_bases

            if final_title:
                collection = match.get_pymongo_collection()
                expected = {"_id": match.id, "thread": None, "final_superseded": False,
                            "final_thread_creation_claimed": True}
                updates = {"thread": match.thread, **{
                    f"participants.{side}.bases": [base.model_dump() if base is not None else None for base in participant.bases]
                    for side, participant in enumerate(match.participants) if match.base_submission
                }}
                bound = await collection.update_one(expected, {"$set": updates})
                if not bound.matched_count:
                    current = await Match.get(match.id)
                    if current is None or current.final_superseded or current.thread != match.thread:
                        raise ThreadMessageBindingError(token)
                    match = current
            else:
                # Only the fields set above: writing the whole participants list would erase a base request saved
                # while the thread was being created. Beanie merges the stored document back, request included.
                await match.set({"thread": match.thread, "final_districts": match.final_districts, **{
                    f"participants.{side}.bases": [base.model_dump() if base is not None else None
                                                   for base in participant.bases]
                    for side, participant in enumerate(match.participants) if match.base_submission
                }})
        if thread.name in (_final_thread_marker(match), _match_thread_marker(match)):
            # The durable ID is recorded, so any failure below resumes the same thread.
            await thread.edit(name=thread_name)
        await finish_district_items(match, consume=True)

        commands = bot.interactions_by_scope.get(ipy.GLOBAL_SCOPE, {})

        def command_mention(name: str) -> str:
            command = commands.get(name)
            if command is not None and command.cmd_id.get(ipy.GLOBAL_SCOPE):
                return bot.mention_command(name)
            return f"`/{name}`"

        if final_title:
            minutes = FINAL_SCOUT_WINDOW // 60
            description = (
                f"- Submit bases with {command_mention('match base submit')} at least **{minutes} minutes** before your match.\n"
                f"- Scout your opponent’s bases with {command_mention('match base scout')}."
            )
            live_match_guidance = ("Agree on a live match time with your opponent. If you can’t find a time that works, "
                                   "you can play a war-style match in the quarterfinals and semifinals.")
        else:
            description = (
                f"- Ping <@&{STAFF_ROLE}> to start the match, and keep an eye on the chat for the next 10 minutes."
                + ("\n- Submit bases (</match base submit:1288780187042971700>) 10 minutes prior to the match."
                   if match.base_submission else "")
            )
            live_match_guidance = ("By default the players attack independently. To attack together, "
                                   "please inform each other and the staff!")

        embed = ipy.Embed(
            title=f"**{player1} vs. {player2}**",
            description=description,
            fields=[
                ipy.EmbedField(
                    name="**Assigned Districts**",
                    value="\n".join(f"{index}. {DISTRICT_EMOJI} {district}"
                                    for index, district in enumerate(match.final_districts, 1)),
                    inline=False,
                ),
                ipy.EmbedField(
                    name="**Scheduling**",
                    value=f"Post a timestamp with {command_mention('timestamp')} or paste one from "
                          "[HammerTime](https://old.hammertime.cyou/en-GB).",
                    inline=False,
                ),
                ipy.EmbedField(
                    name="**Live Matches**",
                    value=live_match_guidance,
                    inline=False,
                ),
                ipy.EmbedField(
                    name="**Rules**",
                    value="1. 2 attacks per district.\n"
                          "2. 3 miners maximum per attack.\n"
                          + ("3. The host manages match timing." if is_final_match(match)
                             else "3. Finish the attacks in 30 minutes."),
                    inline=False,
                ),
            ],
            footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
            color=embed_color(),
        )

        if not match.base_submission:
            notes = [f"- Base submission is disabled for matches between players under {BASE_SUBMISSION_THRESHOLD} Elo."]
        else:
            names = {p.user_id: final_player_link(final, p.user_id, player) if final else mention_user(player)
                     for p, player in zip(match.participants, (player1, player2), strict=True)}
            notes = [f"- {names[p.user_id]} has preset bases." for p in match.participants if any(p.bases)]
            if not is_final_match(match):
                notes.extend(f"- {names[p.user_id]} wish to submit bases." for p in match.participants if p.submit_bases)

        if notes:
            embed.add_field(name="**Notes**", value="\n".join(notes))
        if final_title:
            embed.title = final_title[1]

        submit_button = ipy.Button(
            style=ipy.ButtonStyle.GRAY,
            label="Submit Result",
            custom_id=f"submit_button|{token}",
            emoji=ipy.PartialEmoji(name="📥"),
        )

        rows = [ipy.ActionRow(submit_button)]
        if not final_title:
            # Staff store one side of a war played without a bot schedule or start; scheduled sides have their own.
            rows.insert(0, ipy.ActionRow(ipy.StringSelectMenu(
                *(ipy.StringSelectOption(label=str(player)[:100], value=str(side))
                  for side, player in enumerate((player1, player2))),
                placeholder="📥 Store a player's result", custom_id=f"opening_store|{token}",
            )))

        # Send a match thread message
        msg = await thread.send(
            f"{player1.mention}\n{player2.mention}",
            embed=embed,
            components=rows,
            nonce=f"match|{token}", enforce_nonce=True,
        )
        if not await attach_thread_message(match, int(msg.id)):
            raise ThreadMessageBindingError(token)
        await edit_channel_message(msg, content=f"{msg.content}\n<@&{STAFF_ROLE}>")  # avoids ping
        await msg.pin()

        return str(thread.id)
