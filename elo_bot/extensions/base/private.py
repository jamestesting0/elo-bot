import os
import re
import secrets
from datetime import datetime

import interactions as ipy
import validators

import elo_bot.extensions.base.groups as groups
from elo_bot.config.emojis import CROSS_EMOJI, ERROR_EMOJI, SUCCESS_EMOJI, TICK_EMOJI
from elo_bot.config.game import DISTRICT_CHOICES
from elo_bot.config.presentation import (
    UNAVAILABLE_IMAGE,
)
from elo_bot.db import BaseLayout, Player
from elo_bot.discord.decorators import ignore_repeated_clicks
from elo_bot.discord.interactions import reply_privately
from elo_bot.discord.members import member_guild
from elo_bot.features.base_submission.parsing import parse_base_district
from elo_bot.features.bases.fingerprints.images import attachment_identity, download_base_screenshot
from elo_bot.features.bases.fingerprints.ingestion import replace_source
from elo_bot.db.fingerprint_types import PIPELINE_ID, ExtractionState
from elo_bot.features.bases.layouts.private import (
    clear_private_base_preset,
    find_private_base_action,
    is_preset_base,
    parse_private_list_id,
    private_base_controls,
    update_private_base_message,
)
from elo_bot.features.bases.layouts.ui import base_embed_names, construct_base_embed
from elo_bot.features.bases.screenshots import capture_base_screenshot
from elo_bot.integrations.files import delete_file


# Lists sent before the embed type was kept in their buttons have no embed type segment.
_LIST_STATE = r"[^|]+(?:\|(?:Performance|Defense Log))?"
_BASE_GONE = f"{ERROR_EMOJI} This base is no longer available."


def _owns_private_list(ctx: ipy.ComponentContext) -> bool:
    return not ctx.author or int(ctx.author.id) == int(ctx.message.interaction.user)


class PrivateBaseCommands:
    private_group = groups.private_group

    @private_group.subcommand(sub_cmd_name="add", sub_cmd_description="Add a private base")
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    @ipy.slash_option(
        name="base_ss",
        description="Screenshot of your base",
        opt_type=ipy.OptionType.ATTACHMENT,
        required=False
    )
    @ipy.slash_option(
        name="preset",
        description="Use this base for its district in your new matches",
        opt_type=ipy.OptionType.BOOLEAN,
        required=False
    )
    async def base_private_add(self, ctx: ipy.SlashContext, base_link: str, base_ss: ipy.Attachment | None = None,
                               preset: bool = False):
        await ctx.defer(ephemeral=True)

        player = await Player.find_one(Player.user_id == str(ctx.author.id))
        if not player:
            await ctx.send(f"{ERROR_EMOJI} You are not registered. Please register first.", ephemeral=True)
            return

        player_base_count = await BaseLayout.find(
            BaseLayout.builder_id == str(ctx.author.id),
            BaseLayout.quality == "Private"
        ).count()
        base_count_limit = 10 if player.elo < 1200 else 20
        if player_base_count >= base_count_limit:
            await ctx.send(f"{ERROR_EMOJI} You have reached the maximum number of private bases ({base_count_limit}). "
                           f"Please remove some of your private bases before adding a new one.", ephemeral=True)

            return

        if not validators.url(base_link):
            await ctx.send(f"{ERROR_EMOJI} The link you have provided is invalid.", ephemeral=True)
            return

        district = parse_base_district(base_link)
        if district is None:
            await ctx.send(f"{ERROR_EMOJI} The link you have provided does not look like a Clash of "
                           f"Clans base link.", ephemeral=True)
            return

        helper_base = await BaseLayout.find_one(
            BaseLayout.link == base_link, BaseLayout.quality != "Private"
        )
        if helper_base:
            await ctx.send(f"{ERROR_EMOJI} This base link is already registered as a helper base.", ephemeral=True)
            return
        if await BaseLayout.find_one(BaseLayout.link == base_link, BaseLayout.quality == "Private",
                                     BaseLayout.builder_id != str(ctx.author.id)):
            await ctx.send(f"{ERROR_EMOJI} This base belongs to another player.", ephemeral=True)
            return

        # handle image upload
        token = secrets.token_hex(8)
        temp_path = f"temp/{token}.webp"

        downloaded = False
        file_msg = None
        try:
            if base_ss is not None:
                downloaded = await download_base_screenshot(self.bot, ctx, base_ss.url, temp_path)
                if not downloaded:
                    return
            else:
                downloaded = await capture_base_screenshot(
                    base_link, str(ctx.author.id), temp_path, ctx=ctx, keep_secret=True,
                )
            if downloaded:
                file_msg = await self.bot.owner.send(file=ipy.File(temp_path), silent=True)
                if not file_msg.attachments:
                    await ctx.send(f"{ERROR_EMOJI} Something went wrong when uploading the image.", ephemeral=True)
                    return
        except ipy.errors.HTTPException:
            if base_ss is not None:
                raise
            await ctx.send(f"{ERROR_EMOJI} The screenshot could not be uploaded. No base was changed.", ephemeral=True)
            return
        finally:
            if downloaded or os.path.exists(temp_path):
                await delete_file(temp_path)

        # update database
        expiration_ts = datetime.now().timestamp() + 15 * 86400

        # check if base already exists (even if private)
        existing_base = await BaseLayout.find_one(
            BaseLayout.link == base_link,
            BaseLayout.quality == "Private"
        )
        if existing_base and existing_base.builder_id != str(ctx.author.id):
            await ctx.send(f"{ERROR_EMOJI} This base belongs to another player.", ephemeral=True)
            return
        if existing_base:
            if file_msg is None:
                await ctx.send(f"{ERROR_EMOJI} Screenshot unavailable. Your previous base was kept.",
                               ephemeral=True)
                return
            await replace_source(existing_base, file_msg.attachments[0].url, district,
                                 attachment=attachment_identity(file_msg), metadata={
                                     "expiration_date": expiration_ts,
                                 })
            base = existing_base
        else:
            new_base = BaseLayout(
                district=district,
                link=base_link,
                image_url=file_msg.attachments[0].url if file_msg else UNAVAILABLE_IMAGE,
                records=[],
                expiration_date=expiration_ts,
                builder_id=str(ctx.author.id),
                quality="Private",
                image_attachment=attachment_identity(file_msg) if file_msg else None,
                fingerprint_extraction=ExtractionState(
                    source_revision=0, pipeline_id=PIPELINE_ID,
                ) if file_msg else None,
            )
            await new_base.insert()
            base = new_base

        if preset:
            await player.set({f"base_presets.{district}": base})
        image_status = "Fingerprint extraction pending." if file_msg else "Screenshot unavailable."
        preset_status = " It is now your preset for this district." if preset else ""
        await ctx.send(f"{SUCCESS_EMOJI} You have successfully added a private base for `{district}`.{preset_status} "
                       f"{image_status}", ephemeral=True)

    @private_group.subcommand(sub_cmd_name="view", sub_cmd_description="View your private bases and manage presets")
    @ipy.slash_option(
        name="district",
        description="Filter by district",
        opt_type=ipy.OptionType.STRING,
        choices=DISTRICT_CHOICES
    )
    @ipy.slash_option(
        name="embed_type",
        opt_type=ipy.OptionType.STRING,
        description="The type of embed to display",
        choices=[
            ipy.SlashCommandChoice(name="Performance", value="Performance"),
            ipy.SlashCommandChoice(name="Defense Log", value="Defense Log")
        ]
    )
    async def base_private_view(self, ctx: ipy.SlashContext, district: str = "Any", embed_type: str = "Performance"):
        await ctx.defer(ephemeral=True)

        player = await Player.find_one(Player.user_id == str(ctx.author.id))
        if not player:
            await ctx.send(f"{ERROR_EMOJI} You are not registered. Please register first.", ephemeral=True)
            return

        query = BaseLayout.find(BaseLayout.quality == "Private", BaseLayout.builder_id == str(ctx.author.id))

        if district != "Any":
            query = query.find(BaseLayout.district == district)

        bases = await query.sort("_id").to_list()

        if not bases:
            msg = f"{ERROR_EMOJI} You have no private bases"
            if district != "Any":
                msg += f" for `{district}`"
            msg += "."
            await ctx.send(msg, ephemeral=True)
            return

        base = bases[0]
        guild = await member_guild(ctx)
        embed = construct_base_embed(base, embed_type, names=await base_embed_names(guild, base, embed_type))
        await ctx.send(embed=embed, ephemeral=True, components=private_base_controls(
            district, embed_type, 0, len(bases), base, is_preset=is_preset_base(player, base),
        ))

    @ipy.component_callback(re.compile(rf"^p_base_(left|right|page)\|{_LIST_STATE}\|-?\d+$"))
    async def p_base_pagination(self, ctx: ipy.ComponentContext):
        if not _owns_private_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        district, embed_type, index, _ = parse_private_list_id(ctx.custom_id)
        await update_private_base_message(ctx, district, embed_type, index)

    @ipy.component_callback(re.compile(
        rf"^p_base_preset\|{_LIST_STATE}\|\d+(?:\|[0-9a-f]{{24}}(?:\|(?:add|remove))?)?$"))
    @ignore_repeated_clicks
    async def p_base_preset(self, ctx: ipy.ComponentContext):
        if not _owns_private_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        district, embed_type, index, identity = parse_private_list_id(ctx.custom_id)

        base = await find_private_base_action(ctx, district, identity[0] if identity else None)
        if base is None:
            await update_private_base_message(ctx, district, embed_type, index, _BASE_GONE)
            return
        player = await Player.find_one(Player.user_id == str(ctx.author.id), fetch_links=True)

        if not player:
            # Should not happen if they are adding private bases, but good to check
            await reply_privately(ctx, f"{ERROR_EMOJI} Player not found.")
            return

        remove_requested = identity[1] == "remove" if len(identity) > 1 else None
        if remove_requested is None:
            for row in ctx.message.components:
                for component in row.components:
                    if component.custom_id == ctx.custom_id and component.label in {"Preset Add", "Preset Remove"}:
                        remove_requested = component.label == "Preset Remove"
        if remove_requested is None:
            await update_private_base_message(ctx, district, embed_type, index,
                                              f"{ERROR_EMOJI} This control is outdated. Nothing changed.")
            return
        if remove_requested:
            await clear_private_base_preset(player, base)
            status = f"{SUCCESS_EMOJI} Preset removed for {base.district}."
        else:
            await player.set({f"base_presets.{base.district}": base})
            status = f"{SUCCESS_EMOJI} Preset set for {base.district}."
        await update_private_base_message(ctx, district, embed_type, index, status)

    @ipy.component_callback(re.compile(rf"^p_base_delete\|{_LIST_STATE}\|\d+(?:\|[0-9a-f]{{24}})?$"))
    @ignore_repeated_clicks
    async def p_base_delete(self, ctx: ipy.ComponentContext):
        if not _owns_private_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        district, embed_type, index, identity = parse_private_list_id(ctx.custom_id)
        base = await find_private_base_action(ctx, district, identity[0] if identity else None)
        if base is None:
            await update_private_base_message(ctx, district, embed_type, index, _BASE_GONE)
            return

        state = f"{district}|{embed_type}"
        await ctx.edit_origin(content="Delete this base? This cannot be undone.", components=[ipy.ActionRow(
            ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=CROSS_EMOJI,
                       custom_id=f"p_base_page|{state}|{index}"),
            ipy.Button(style=ipy.ButtonStyle.SUCCESS, label="Confirm", emoji=TICK_EMOJI,
                       custom_id=f"p_base_delete_confirm|{state}|{index}|{base.id}"),
        )])

    @ipy.component_callback(re.compile(rf"^p_base_delete_confirm\|{_LIST_STATE}\|\d+\|[0-9a-f]{{24}}$"))
    @ignore_repeated_clicks
    async def p_base_delete_confirm(self, ctx: ipy.ComponentContext):
        if not _owns_private_list(ctx):
            await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
            return

        await ctx.defer(edit_origin=True)
        district, embed_type, index, (base_id,) = parse_private_list_id(ctx.custom_id)
        base = await find_private_base_action(ctx, district, base_id)
        if base is None:
            await update_private_base_message(ctx, district, embed_type, index, _BASE_GONE)
            return

        player = await Player.find_one(Player.user_id == str(ctx.author.id))
        if player:
            await clear_private_base_preset(player, base)

        deleted = await base.get_pymongo_collection().delete_one({
            "_id": base.id, "quality": "Private", "builder_id": str(ctx.author.id), "district": base.district,
        })
        if deleted.deleted_count == 0:
            await update_private_base_message(
                ctx, district, embed_type, index,
                f"{ERROR_EMOJI} This base changed or is no longer available to delete. Nothing was deleted.",
            )
            return
        # The index now points at the next base, or the list clamps to the new last one.
        await update_private_base_message(ctx, district, embed_type, index, f"{SUCCESS_EMOJI} Base deleted.")
