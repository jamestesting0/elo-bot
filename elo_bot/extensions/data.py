import logging
import anyio
from beanie.odm.operators.update.general import Set

from elo_bot.features.leaderboards.refresh import request_leaderboard_player_reload
from elo_bot.features.matches.resources import free_match_clans
from elo_bot.features.players.match_choices import clear_match_id_choices, forget_match_id_choice
from elo_bot.features.hosting.war import result_store
from elo_bot.features.results.operations import ResultOperationConflict, cancel_result_operation, delete_archived_result
from elo_bot.features.matches.cleanup import delete_unreserved_match, has_reserved_match_slots
from elo_bot.features.players.data_boundary import PLAYER_DATA_BOUNDARY, PlayerDataReset
import interactions as ipy
from elo_bot.config.emojis import ERROR_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import GUILD_IDS, LVL1_ROLES, LVL2_ROLES
from elo_bot.db import Match, Player, RecordedMatch, Season, Helper, BaseLayout
import asyncio
import re
from contextlib import AsyncExitStack
from weakref import WeakValueDictionary

from datetime import datetime

import coc
import json
from elo_bot.core.match_results import is_valid_match_result_entry
from elo_bot.core.parsing import past_timestamp
from elo_bot.discord.files import memory_file
from elo_bot.discord.interactions import confirm_prompt
from elo_bot.discord.members import fetch_member_otherwise_user
from elo_bot.features.results.edit_ui import (
    DELETE_PROMPT,
    delete_prompt_components,
    elo_change_modal,
    match_edit_message,
    score_modal,
    time_modal,
    type_modal,
)
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.features.results.edits import (
    CHANGED as MATCH_CHANGED,
    MatchEditError,
    load_match_edit,
    open_match_edit,
    save_match_edit,
    source_match,
    store_match_edit,
    with_elo_change,
    with_score,
    with_time,
    with_type,
)
from elo_bot.features.finals.administration import migrate_final_identity, guard_result_deletion, guard_full_reset
from elo_bot.core.finals import FinalError


async def _edit_card(ctx: ipy.ComponentContext | ipy.ModalContext, **payload) -> None:
    """Edit the editor card after the click or modal submission was deferred with `edit_origin`."""
    if isinstance(ctx, ipy.ComponentContext):
        await ctx.edit_origin(**payload)
    else:
        await ctx.edit("@original", **payload)


async def _unchanged(draft):
    return draft


CARD_CHANGED = f"{ERROR_EMOJI} The card changed. Review it, then delete again."
RESULT_IN_PROGRESS = f"{ERROR_EMOJI} A new result for this match is being recorded. Try again once it finishes."


def _result_in_progress(match: Match | None) -> bool:
    operation = match.result_operation if match else None
    return bool(operation and not operation.completed and not operation.cancelled)


# One edit of a card at a time, so its redraws reach Discord in the order the edits were stored.
_CARD_LOCKS: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


def _card_lock(ctx: ipy.ComponentContext | ipy.ModalContext) -> asyncio.Lock:
    return _CARD_LOCKS.setdefault(ctx.custom_id.split("|")[1], asyncio.Lock())


def _option_label(ctx: ipy.ComponentContext, fallback: str) -> str:
    """The picked option's label, read from the card so opening a modal needs no lookup."""
    options = (option for row in ctx.message.components for menu in row.components
               for option in getattr(menu, "options", None) or [])
    return next((option.label for option in options if option.value == ctx.values[0]), fallback)


class DataCommands(ipy.Extension):
    def __init__(self, bot):
        self.bot: ipy.Client = bot

    @property
    def coc_client(self) -> coc.Client:
        return self.bot.coc_client

    base = ipy.SlashCommand(name="data", description="", scopes=GUILD_IDS)

    edit_group = base.group(name="edit", description="")

    @edit_group.subcommand(sub_cmd_name="highest-elo", sub_cmd_description="Edit the player's highest elo")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="user",
        description="A user registered in the elo system",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="highest_elo",
        description="The new highest elo of the user",
        opt_type=ipy.OptionType.INTEGER,
        min_value=0,
        required=True
    )
    async def data_edit_highest_elo(self, ctx: ipy.SlashContext, user: ipy.User, highest_elo: int):
        await ctx.defer(ephemeral=True)

        player = await Player.find_one(Player.user_id == str(user.id))
        if not player:
            await ctx.send(f"{ERROR_EMOJI} The user is not registered in the elo system.", ephemeral=True)

            return

        old_highest_elo = player.highest_elo
        player.highest_elo = highest_elo
        await player.save_changes()

        await ctx.send(f"{SUCCESS_EMOJI} **{user}**'s highest elo is now changed: "
                       f"`{old_highest_elo}` → `{player.highest_elo}`", ephemeral=True)

    @edit_group.subcommand(sub_cmd_name="elo", sub_cmd_description="Edit the player's elo")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="user",
        description="A user registered in the elo system",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="elo",
        description="The new elo of the user",
        opt_type=ipy.OptionType.INTEGER,
        min_value=0,
        required=True
    )
    async def data_edit_elo(self, ctx: ipy.SlashContext, user: ipy.User, elo: int):
        await ctx.defer(ephemeral=True)

        player = await Player.find_one(Player.user_id == str(user.id))
        if not player:
            await ctx.send(f"{ERROR_EMOJI} The user is not registered in the elo system.", ephemeral=True)

            return

        old_elo = player.elo
        player.elo = elo
        if player.elo > player.highest_elo:
            player.highest_elo = player.elo
        await player.save_changes()

        await ctx.send(f"{SUCCESS_EMOJI} **{user}**'s elo is now changed: "
                       f"`{old_elo}` → `{player.elo}`", ephemeral=True)

    @edit_group.subcommand(sub_cmd_name="priority", sub_cmd_description="Edit player's ability to enter priority queue")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="user",
        description="A user registered in the elo system",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="priority",
        description="Change the player's priority status",
        opt_type=ipy.OptionType.BOOLEAN,
        required=True
    )
    async def data_edit_priority(self, ctx: ipy.SlashContext, user: ipy.User, priority: bool):
        await ctx.defer(ephemeral=True)

        player = await Player.find_one(Player.user_id == str(user.id))
        if not player:
            await ctx.send(f"{ERROR_EMOJI} The user is not registered in the elo system.", ephemeral=True)

            return

        player.priority = priority
        await player.save_changes()

        await ctx.send(f"{SUCCESS_EMOJI} **{user}**'s priority status is now changed to `{priority}`",
                       ephemeral=True)

    @edit_group.subcommand(sub_cmd_name="tag", sub_cmd_description="Edit a player's in-game tag")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(
        name="user",
        description="A user registered in the elo system",
        opt_type=ipy.OptionType.USER,
        required=True
    )
    @ipy.slash_option(
        name="player_tag",
        description="The player's new in-game tag",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def data_edit_tag(self, ctx: ipy.SlashContext, user: ipy.User, player_tag: str):
        await ctx.defer(ephemeral=True)

        player_doc = await Player.find_one(Player.user_id == str(user.id))
        if not player_doc:
            await ctx.send(f"{ERROR_EMOJI} The user is not registered in the elo system.", ephemeral=True)

            return

        try:
            coc_player: coc.Player = await self.coc_client.get_player(player_tag)
        except coc.errors.NotFound:
            await ctx.send(f"{ERROR_EMOJI} The player tag you have provided is invalid.", ephemeral=True)
            return
        except coc.errors.Maintenance:
            await ctx.send(f"{ERROR_EMOJI} Please try again after the maintenance break has ended.",
                           ephemeral=True)
            return

        if coc_player.tag == player_doc.tag:
            await ctx.send(f"{ERROR_EMOJI} The player tag is already linked to the chosen user.",
                           ephemeral=True)

            return

        existing_player = await Player.find_one(Player.tag == coc_player.tag)
        if existing_player:
            await ctx.send(f"{ERROR_EMOJI} The player tag is already linked to another player.",
                           ephemeral=True)

            return

        player_doc.tag = coc_player.tag
        await player_doc.save_changes()

        await ctx.send(f"{SUCCESS_EMOJI} The **{user}**'s in-game tag is now changed to "
                       f"`{coc_player.tag}`.", ephemeral=True)

    @edit_group.subcommand(sub_cmd_name="match", sub_cmd_description="Edit a recorded match")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="match_id",
        description="The ID of the match to edit",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True,
        required=True
    )
    async def data_edit_match(self, ctx: ipy.SlashContext, match_id: str):
        await ctx.defer(ephemeral=True)

        recorded_match = await RecordedMatch.find_one(RecordedMatch.id == match_id)
        if not recorded_match:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a match with the ID `{match_id}`.", ephemeral=True)
            return

        users = list(recorded_match.players)
        people = await asyncio.gather(*(fetch_member_otherwise_user(ctx.guild, self.bot, user) for user in users))
        names = {user: person.display_name for user, person in zip(users, people) if person}
        draft = await open_match_edit(recorded_match, str(ctx.author.id), names)
        await ctx.send(**match_edit_message(draft), ephemeral=True)

    async def _redraw_match_edit(self, ctx, edit, content: str = "") -> None:
        """Run one edit of the draft after the click is deferred, then show the card again."""
        async with _card_lock(ctx):
            try:
                draft = await load_match_edit(ctx.custom_id.split("|")[1], str(ctx.author.id))
                draft = await edit(draft)
            except MatchEditError as error:
                await _edit_card(ctx, content=f"{ERROR_EMOJI} {error}", embeds=[], components=[])
                return
            await _edit_card(ctx, **match_edit_message(draft, content))

    @ipy.component_callback(re.compile(r"^match_edit_score\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_score(self, ctx: ipy.ComponentContext):
        _, side, index, score = ctx.values[0].split("|")
        await ctx.send_modal(score_modal(ctx.custom_id.split("|")[1], side, index,
                                         _option_label(ctx, "Edit Score"), score))

    @ipy.modal_callback(re.compile(r"^match_edit_score_modal\|[a-f0-9]{24}\|[01]\|\d+$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_score_modal(self, ctx: ipy.ModalContext, score: str):
        score = score.strip()
        if not is_valid_match_result_entry(score):
            await ctx.send(f"{ERROR_EMOJI} Enter the score as stars.destruction, from `0.0` to `3.100`.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        _, _, side, index = ctx.custom_id.split("|")
        await self._redraw_match_edit(ctx, lambda draft: store_match_edit(
            draft, with_score(draft.edited, int(side), int(index), score)))

    @ipy.component_callback(re.compile(r"^match_edit_detail\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_detail(self, ctx: ipy.ComponentContext):
        draft_id = ctx.custom_id.split("|")[1]
        kind, *values = ctx.values[0].split("|")
        match kind:
            case "elo":
                side, elo_change = values
                await ctx.send_modal(elo_change_modal(draft_id, side, _option_label(ctx, "Edit Elo Change"),
                                                      elo_change))
            case "time":
                await ctx.send_modal(time_modal(draft_id, values[0]))
            case "type":
                await ctx.send_modal(type_modal(draft_id, values[0]))

    @ipy.modal_callback(re.compile(r"^match_edit_elo_modal\|[a-f0-9]{24}\|[01]$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_elo_modal(self, ctx: ipy.ModalContext, elo_change: str):
        elo_change = elo_change.strip()
        if not re.fullmatch(r"[+-]?\d{1,4}", elo_change):
            await ctx.send(f"{ERROR_EMOJI} Enter the Elo change as a whole number, e.g. `+15` or `-15`.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        side = int(ctx.custom_id.split("|")[2])
        await self._redraw_match_edit(ctx, lambda draft: store_match_edit(
            draft, with_elo_change(draft.edited, side, int(elo_change))))

    @ipy.modal_callback(re.compile(r"^match_edit_time_modal\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_time_modal(self, ctx: ipy.ModalContext, time: str):
        timestamp = past_timestamp(time, datetime.now().timestamp())
        if timestamp is None:
            await ctx.send(f"{ERROR_EMOJI} Enter a past time as Unix seconds or a Discord timestamp.",
                           ephemeral=True)
            return
        await ctx.defer(edit_origin=True)
        await self._redraw_match_edit(ctx, lambda draft: store_match_edit(draft, with_time(draft.edited, timestamp)))

    @ipy.modal_callback(re.compile(r"^match_edit_type_modal\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_type_modal(self, ctx: ipy.ModalContext, match_type: list[str]):
        await ctx.defer(edit_origin=True)
        is_challenge = match_type[0] == "challenge"
        await self._redraw_match_edit(ctx, lambda draft: store_match_edit(
            draft, with_type(draft.edited, is_challenge)))

    @ipy.component_callback(re.compile(r"^match_edit_(save|discard|delete_cancel)\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_action(self, ctx: ipy.ComponentContext):
        data_generation = PLAYER_DATA_BOUNDARY.generation
        await ctx.defer(edit_origin=True)
        action = ctx.custom_id.split("|")[0]
        if action != "match_edit_save":
            await self._redraw_match_edit(ctx, lambda draft: store_match_edit(draft, draft.original)
                                          if action == "match_edit_discard" else _unchanged(draft))
            return
        async with _card_lock(ctx):
            try:
                draft = await load_match_edit(ctx.custom_id.split("|")[1], str(ctx.author.id))
            except MatchEditError as error:
                await ctx.edit_origin(content=f"{ERROR_EMOJI} {error}", embeds=[], components=[])
                return
            try:
                draft = await save_match_edit(draft, data_generation)
            except (MatchEditError, PlayerDataReset) as error:
                # Nothing was saved; the edits stay on the card.
                await ctx.edit_origin(**match_edit_message(draft, f"{ERROR_EMOJI} {error}"))
                return
            await ctx.edit_origin(**match_edit_message(draft, f"{SUCCESS_EMOJI} The match is updated."))
        request_leaderboard_player_reload(self.bot)

    @ipy.component_callback(re.compile(r"^match_edit_delete\|[a-f0-9]{24}\|\d+$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_delete(self, ctx: ipy.ComponentContext):
        _, draft_id, revision = ctx.custom_id.split("|")
        await ctx.defer(edit_origin=True)
        async with _card_lock(ctx):
            try:
                draft = await load_match_edit(draft_id, str(ctx.author.id))
            except MatchEditError as error:
                await ctx.edit_origin(content=f"{ERROR_EMOJI} {error}", embeds=[], components=[])
                return
            if str(draft.revision) != revision:
                await ctx.edit_origin(**match_edit_message(draft, CARD_CHANGED))
                return
            await ctx.edit_origin(**{**match_edit_message(draft, DELETE_PROMPT),
                                     "components": delete_prompt_components(draft_id, revision)})

    @ipy.component_callback(re.compile(r"^match_edit_delete_confirm\|[a-f0-9]{24}\|\d+$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_delete_confirm(self, ctx: ipy.ComponentContext):
        data_generation = PLAYER_DATA_BOUNDARY.generation
        await ctx.defer(edit_origin=True)
        async with _card_lock(ctx):
            try:
                draft = await load_match_edit(ctx.custom_id.split("|")[1], str(ctx.author.id))
            except MatchEditError as error:
                await ctx.edit_origin(content=f"{ERROR_EMOJI} {error}", embeds=[], components=[])
                return
            # The prompt names the card it was opened from; a later edit or save needs a new look first.
            if str(draft.revision) != ctx.custom_id.split("|")[2]:
                await ctx.edit_origin(**match_edit_message(draft, CARD_CHANGED))
                return
            await ctx.edit_origin(content=await self._delete_match(draft.original.id, data_generation, draft.original),
                                  embeds=[], components=[])

    @ipy.component_callback(re.compile(r"^match_edit_export\|[a-f0-9]{24}$"))
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def match_edit_export(self, ctx: ipy.ComponentContext):
        await ctx.defer(ephemeral=True)
        try:
            draft = await load_match_edit(ctx.custom_id.split("|")[1], str(ctx.author.id))
        except MatchEditError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        recorded_match = await RecordedMatch.find_one(RecordedMatch.id == draft.original.id)
        if not recorded_match:
            await ctx.send(f"{ERROR_EMOJI} Unable to fetch a match with the ID `{draft.original.id}`.", ephemeral=True)
            return
        exported = json.dumps(recorded_match.model_dump(mode="json"), indent=4).encode()
        await ctx.send(file=memory_file(exported, f"{recorded_match.id}.json"), ephemeral=True)

    @edit_group.subcommand(sub_cmd_name="player", sub_cmd_description="Edit a player's user ID")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="old_user_id",
        description="The player's old user ID",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    @ipy.slash_option(
        name="new_user_id",
        description="The player's new user ID",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def data_edit_player(self, ctx: ipy.SlashContext, old_user_id: str, new_user_id: str):
        await ctx.defer(ephemeral=True)

        old_user_id = old_user_id.strip()
        new_user_id = new_user_id.strip()

        if old_user_id == new_user_id:
            await ctx.send(f"{ERROR_EMOJI} The old and new user IDs cannot be the same.", ephemeral=True)

            return

        player_doc = await Player.find_one(Player.user_id == old_user_id)
        if not player_doc:
            await ctx.send(
                f"{ERROR_EMOJI} Unable to find a player with user ID `{old_user_id}`.",
                ephemeral=True
            )

            return

        existing_player = await Player.find_one(Player.user_id == new_user_id)
        if existing_player:
            await ctx.send(
                f"{ERROR_EMOJI} User ID `{new_user_id}` is already linked to another player.",
                ephemeral=True
            )

            return

        recorded_matches = await RecordedMatch.find_all().to_list()

        conflicting_match_ids = [
            match.id
            for match in recorded_matches
            if old_user_id in match.players and new_user_id in match.players
        ]
        if conflicting_match_ids:
            match_preview = ", ".join(f"`{match_id}`" for match_id in conflicting_match_ids[:10])
            if len(conflicting_match_ids) > 10:
                match_preview += ", ..."

            await ctx.send(
                f"{ERROR_EMOJI} Migration aborted because both user IDs already exist in these recorded matches: "
                f"{match_preview}",
                ephemeral=True
            )

            return

        helper_doc = await Helper.find_one(Helper.user_id == old_user_id)
        helper_doc_with_new_id = await Helper.find_one(Helper.user_id == new_user_id)
        base_layouts = await BaseLayout.find(BaseLayout.builder_id == old_user_id).to_list()
        seasons = await Season.find_all().to_list()

        if helper_doc and helper_doc_with_new_id:
            await ctx.send(
                f"{ERROR_EMOJI} User ID `{new_user_id}` is already linked to a helper profile.",
                ephemeral=True
            )

            return

        try:
            await migrate_final_identity(old_user_id, new_user_id, str(ctx.author.id))
        except FinalError as error:
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        player_doc.user_id = new_user_id
        await player_doc.save_changes()

        if helper_doc:
            helper_doc.user_id = new_user_id
            await helper_doc.save_changes()

        updated_base_layouts = 0
        for base_layout in base_layouts:
            base_layout.builder_id = new_user_id
            await base_layout.save_changes()
            updated_base_layouts += 1

        updated_recorded_matches = 0
        updated_opponents = 0
        for recorded_match in recorded_matches:
            changed = False
            key_updated = False

            players_map = dict(recorded_match.players)

            if old_user_id in players_map:
                old_player_stats = players_map.pop(old_user_id)
                players_map[new_user_id] = old_player_stats
                key_updated = True
                changed = True

            for stats in players_map.values():
                if stats.opponent == old_user_id:
                    stats.opponent = new_user_id
                    updated_opponents += 1
                    changed = True

            if not changed:
                continue

            recorded_match.players = players_map
            await recorded_match.save()
            if key_updated:
                updated_recorded_matches += 1

        updated_seasons = 0
        updated_season_player_entries = 0
        updated_season_builder_entries = 0
        for season in seasons:
            changed = False
            for player_data in season.players:
                if player_data.player_id == old_user_id:
                    player_data.player_id = new_user_id
                    updated_season_player_entries += 1
                    changed = True

            for district_data_list in season.districts.values():
                for district_data in district_data_list:
                    if district_data.builder_id == old_user_id:
                        district_data.builder_id = new_user_id
                        updated_season_builder_entries += 1
                        changed = True

            if changed:
                await season.save()
                updated_seasons += 1

        await ctx.send(
            f"{SUCCESS_EMOJI} Completed player migration:\n"
            f"`Player.user_id`: `{old_user_id}` → `{new_user_id}`\n"
            f"`Helper.user_id`: `{old_user_id}` → `{new_user_id}`\n"
            f"`BaseLayout.builder_id` updated: `{updated_base_layouts}`\n"
            f"`RecordedMatch.players` updated: `{updated_recorded_matches}`\n"
            f"`MatchPlayerStats.opponent` updated: `{updated_opponents}`\n"
            f"`Season` docs updated: `{updated_seasons}`\n"
            f"`Season.players[].player_id` entries updated: `{updated_season_player_entries}`\n"
            f"`Season.districts[].builder_id` entries updated: `{updated_season_builder_entries}`",
            ephemeral=True
        )
        request_leaderboard_player_reload(self.bot)

    export_group = base.group(name="delete", description="")

    @export_group.subcommand(sub_cmd_name="match", sub_cmd_description="Delete a player's match")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="match_id",
        description="The ID of the match to delete",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True,
        required=True
    )
    async def data_delete_match(self, ctx: ipy.SlashContext, match_id: str):
        data_generation = PLAYER_DATA_BOUNDARY.generation
        await ctx.defer(ephemeral=True)
        await ctx.send(await self._delete_match(match_id, data_generation), ephemeral=True)

    async def _delete_match(self, match_id: str, data_generation: int,
                            expected: ResultRecordSnapshot | None = None) -> str:
        """`expected` is the record an editor showed; a match that changed since then is not deleted."""
        try:
            await guard_result_deletion(match_id)
        except FinalError as error:
            return f"{ERROR_EMOJI} {error}"

        recorded_match = await RecordedMatch.find_one(RecordedMatch.id == match_id)
        if not recorded_match:
            return f"{ERROR_EMOJI} Unable to fetch a match with the ID `{match_id}`."

        async def remove_record(record: RecordedMatch, *, archived: bool = False) -> str:
            if not archived or not await delete_archived_result(record):
                match_reference = record.to_ref()
                for player_id, stats in record.players.items():
                    await Player.get_pymongo_collection().update_one(
                        {"user_id": player_id, "matches": match_reference},
                        {"$inc": {"elo": -stats.elo_change}, "$pull": {"matches": match_reference}},
                    )
                await record.delete()
            await forget_match_id_choice(self.bot, record.id)
            request_leaderboard_player_reload(self.bot)
            return f"{SUCCESS_EMOJI} The match is successfully deleted."

        replaced = f"{ERROR_EMOJI} This match record was already deleted or replaced."
        record_lock = result_store.RESULT_FINALIZATION_LOCKS.setdefault(f"record:{match_id}", anyio.Lock())
        async with record_lock:
            current = await RecordedMatch.find_one(RecordedMatch.id == match_id)
            if not current or current.operation_key != recorded_match.operation_key:
                return replaced
            # Saving an edit takes this lock too, so the record's contents cannot change after this check.
            if expected is not None and ResultRecordSnapshot.model_validate(current.model_dump()) != expected:
                return f"{ERROR_EMOJI} {MATCH_CHANGED}"
            recorded_match = current
            association = {
                "result_operation.record.id": recorded_match.id,
                "result_operation.record.operation_key": recorded_match.operation_key,
            }
            manual_key = recorded_match.manual_submission_key
            related_match = await Match.find_one(association) if recorded_match.operation_key and not manual_key else None
            try:
                if related_match:
                    lock = result_store.RESULT_FINALIZATION_LOCKS.setdefault(related_match.token, anyio.Lock())
                    async with lock, PLAYER_DATA_BOUNDARY.write(data_generation):
                        current = await RecordedMatch.find_one(RecordedMatch.id == match_id)
                        if not current or current.operation_key != recorded_match.operation_key:
                            return replaced
                        locked_match = related_match.id
                        related_match = await Match.find_one(association)
                        if related_match is None and _result_in_progress(await Match.get(locked_match)):
                            return RESULT_IN_PROGRESS
                        if related_match:
                            await cancel_result_operation(related_match, current)
                        return await remove_record(current, archived=related_match is None)
                elif manual_key:
                    lock = result_store.RESULT_FINALIZATION_LOCKS.setdefault(manual_key, anyio.Lock())
                    async with lock, PLAYER_DATA_BOUNDARY.write(data_generation):
                        current = await RecordedMatch.find_one(RecordedMatch.id == match_id)
                        if not current or current.operation_key != recorded_match.operation_key:
                            return replaced
                        return await remove_record(current)
                else:
                    # `/match resubmit` moves the record out of `record` while it replaces it.
                    source = await source_match(recorded_match.id, recorded_match.operation_key)
                    async with AsyncExitStack() as stack:
                        if source:
                            await stack.enter_async_context(
                                result_store.RESULT_FINALIZATION_LOCKS.setdefault(source.token, anyio.Lock()))
                            if _result_in_progress(await Match.get(source.id)):
                                return RESULT_IN_PROGRESS
                        await stack.enter_async_context(PLAYER_DATA_BOUNDARY.write(data_generation))
                        current = await RecordedMatch.find_one(RecordedMatch.id == match_id)
                        if not current or current.operation_key != recorded_match.operation_key:
                            return replaced
                        return await remove_record(current, archived=True)
            except (PlayerDataReset, ResultOperationConflict) as error:
                return f"{ERROR_EMOJI} {error}"

    reset_group = base.group(name="reset", description="")

    @reset_group.subcommand(sub_cmd_name="elo", sub_cmd_description="Reset all players' elo")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    @ipy.slash_option(
        name="elo",
        description="The elo of players after the reset",
        opt_type=ipy.OptionType.INTEGER,
        min_value=0
    )
    async def data_reset_elo(self, ctx: ipy.SlashContext, elo: int = 1000):
        used = await confirm_prompt(
            ctx, f"Are you sure that you would like to set **every** player's Elo to `{elo}`?"
                 "\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            return

        try:
            async with PLAYER_DATA_BOUNDARY.reset():
                await Player.find_all().update(Set({Player.elo: elo}))

                await used.edit_origin(content=f"{SUCCESS_EMOJI} All players' elo is now set to `{elo}`.",
                                       components=[])
        except PlayerDataReset as error:
            await used.edit_origin(content=f"{ERROR_EMOJI} {error}", components=[])

    @reset_group.subcommand(sub_cmd_name="all", sub_cmd_description="Reset all data of the players")
    @ipy.check(ipy.has_any_role(*LVL1_ROLES))
    async def data_reset_all(self, ctx: ipy.SlashContext):
        used = await confirm_prompt(
            ctx, "Are you sure that you would like to **reset** every player's data and delete every match?"
                 "\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            return

        async def report(outcome: str) -> None:
            await used.edit_origin(content=outcome, components=[])

        matches: list[Match] = []
        deleted = freed = 0
        # Each flag is set as soon as its step completes; the receipt is built from them.
        players_reset = records_deleted = finished = False

        def completed() -> str:
            """What the reset already did; the matches before a failure stay deleted."""
            if not deleted:
                done = "No match was deleted"
            elif freed == deleted:
                done = f"{deleted} of {len(matches)} matches were already deleted and their clans freed"
            else:
                done = (f"{deleted} of {len(matches)} matches were already deleted; the clans of "
                        f"{deleted - freed} of them may still be held")
            if records_deleted:
                return done + (". Player data was reset and recorded matches were deleted, but match ID "
                               "suggestions were not cleared")
            return done + (". Player data was reset, but recorded matches were not deleted" if players_reset
                           else ". Player data and recorded matches were not reset")

        try:
            async with PLAYER_DATA_BOUNDARY.reset():
                await guard_full_reset()
                matches = await Match.find_all().to_list()
                for match in matches:
                    if has_reserved_match_slots(match):
                        await report(
                            f"{ERROR_EMOJI} Match `{match.token}` still has reserved stored bases. "
                            "Use **Undo** on its stored-base message before retrying `/data reset all`. "
                            "Player data was not reset.",
                        )
                        return
                for match in matches:
                    if not await delete_unreserved_match(match, allow_pending_operations=True):
                        await report(
                            f"{ERROR_EMOJI} Match <#{match.thread}> changed during reset, so the reset stopped. "
                            f"{completed()}. Use **Undo** on any stored bases before trying again.",
                        )
                        return
                    deleted += 1
                    await free_match_clans(match)
                    freed += 1

                # Reset all player data
                await Player.find_all().update(Set({
                    Player.elo: 1000,
                    Player.highest_elo: 1000,
                    Player.wins: 0,
                    Player.avg_stars: 0.0,
                    Player.avg_destruction: 0.0,
                    Player.opponent_avg_stars: 0.0,
                    Player.opponent_avg_destruction: 0.0,
                    Player.last_cancel: None,
                    Player.matches: [],
                    Player.last_challenged: []
                }))
                players_reset = True

                # Clear all matches in MongoDB
                await RecordedMatch.delete_all()
                records_deleted = True
                await clear_match_id_choices(self.bot)
                finished = True

                await report(f"{SUCCESS_EMOJI} All data of the players are now reset.")
                request_leaderboard_player_reload(self.bot)
        except Exception as error:
            expected = isinstance(error, (PlayerDataReset, FinalError))
            if finished:
                raise  # Everything was reset; only the reply failed.
            if expected and not (deleted or players_reset):
                await report(f"{ERROR_EMOJI} {error}")
                return
            # Reported, not swallowed: the staff member must learn what was already deleted.
            logging.exception("/data reset all stopped partway")
            reason = str(error) if expected else "Check the logs before trying again."
            await report(f"{ERROR_EMOJI} The reset failed partway. {completed()}. {reason}")

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Data commands loaded")
