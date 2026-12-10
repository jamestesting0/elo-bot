import difflib
import logging
import os
import secrets
import tempfile
from datetime import datetime

import anyio
import interactions as ipy
import validators
from beanie import PydanticObjectId
from interactions import utils

import elo_bot.extensions.base.groups as groups
import elo_bot.features.hosting.war.helper_preserve as helper_preserve
from elo_bot.core.links import extract_base_link, format_base_link
from elo_bot.config.emojis import ERROR_EMOJI, IMPORTANT_EMOJI, SUCCESS_EMOJI
from elo_bot.config.ids import (
    BASE_RENEWAL_LOGS_CHANNEL,
    BASE_RENEWAL_THREAD,
    LVL1_ROLES,
    LVL3_ROLES,
    MAIN_GUILD,
    WHITELISTED_STAFFS,
)
from elo_bot.config.presentation import (
    FOOTER_TEXT,
    LINE_SEPERATOR_GIF,
    RED_COLOR,
)
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.db import BaseLayout
from elo_bot.discord.checks import has_any, has_any_id
from elo_bot.discord.interactions import confirm_prompt, reply_privately
from elo_bot.discord.members import member_guild
from elo_bot.extensions.base.groups import BASE_QUALITY_CHOICES
from elo_bot.features.base_submission.parsing import parse_base_district
from elo_bot.features.bases.fingerprints.images import attachment_identity, download_base_screenshot
from elo_bot.features.bases.fingerprints.ingestion import replace_source
from elo_bot.features.bases.fingerprints.types import FingerprintError
from elo_bot.db.fingerprint_types import PIPELINE_ID, ExtractionState
from elo_bot.features.bases.layouts.private import clear_base_presets
from elo_bot.features.bases.layouts.queries import BaseAutocompleteRow, BaseExtractionAutocompleteRow
from elo_bot.features.bases.layouts.ui import (
    _builder_choice_label,
    _builder_names,
    _cached_user_name,
    base_embed_names,
    construct_base_embed,
)
from elo_bot.features.bases.screenshots import capture_base_screenshot
from elo_bot.integrations.files import delete_file


def missing_base_message(base_link: str) -> str:
    """Explain a failed lookup. Stored bases are found by exact link first, so an older link stays manageable."""
    if parse_base_district(base_link) is None:
        return f"{ERROR_EMOJI} The link you have provided does not look like a Clash of Clans base link."
    return f"{ERROR_EMOJI} This base is not stored in the helper's base bank."


def renewal_link_error(old_link: str, new_link: str) -> str | None:
    """Why `new_link` cannot replace `old_link`; the reminder's form and `/base renew` share these checks."""
    new_district = parse_base_district(new_link)
    if new_district is None:
        return "The link you have provided does not look like a Clash of Clans base link."
    old_district = parse_base_district(old_link)
    if old_district is None:
        return "The original base link is invalid. Reopen the base to renew it."
    if old_district != new_district:
        return (f"Your district of your renewed link is incorrect. The district of the link you provided is "
                f"`{new_district}`, but the expected district is `{old_district}`.")
    if old_link == new_link:
        return "The new link you have entered is the same as the old link."
    return None


async def renew_base_link(base: BaseLayout, new_link: str | None) -> bool:
    """Extend the expiry and optionally replace the link, conditioned on the state that was read.

    Two staff renewing the same base cannot both apply; False means another renewal got there first.
    """
    changes = {"expiration_date": datetime.now().timestamp() + 15 * 86400}
    update = {"$set": changes}
    if new_link:
        changes["link"] = new_link
        update["$addToSet"] = {"previous_links": base.link}
    renewed = await base.get_pymongo_collection().update_one(
        {"_id": base.id, "link": base.link, "expiration_date": base.expiration_date}, update,
    )
    if renewed.matched_count == 0:
        return False
    base.expiration_date = changes["expiration_date"]
    base.link = changes.get("link", base.link)
    return True


def _mention(user_id: str | None) -> str:
    return f"<@{user_id}>" if user_id else "None"


async def find_base(base_link: str) -> BaseLayout | None:
    """A pasted link, or the base ID `base_autocomplete` suggests, which stays the same when other bases change."""
    if PydanticObjectId.is_valid(base_link):
        return await BaseLayout.get(PydanticObjectId(base_link))
    return await BaseLayout.find_one(BaseLayout.link == base_link)


class BaseManagementCommands:
    base = groups.base

    async def send_base_renewal_log(self, base: BaseLayout) -> None:
        embed = ipy.Embed(
            title=f"{base.district} Base Renewed",
            description=format_base_link(base.link),
            color=embed_color(),
        )
        embed.set_image(base.image_url)
        channel = await self.bot.fetch_channel(BASE_RENEWAL_LOGS_CHANNEL)
        await channel.send(embed=embed)

    async def send_base_renewal_failure_log(self, base: BaseLayout, notification: str) -> None:
        embed = ipy.Embed(
            title=f"{base.district} Base Renewal Failed",
            description=f"{format_base_link(base.link)}\n\n{notification}",
            color=RED_COLOR,
        )
        embed.set_image(base.image_url)
        channel = await self.bot.fetch_channel(BASE_RENEWAL_LOGS_CHANNEL)
        await channel.send(embed=embed)

    @base.subcommand(sub_cmd_name="info", sub_cmd_description="Show detailed information of a base")
    @ipy.check(ipy.has_any_role(*LVL3_ROLES))
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True,
        required=True
    )
    @ipy.slash_option(
        name="embed_type",
        description="The type of embed to display",
        choices=[
            ipy.SlashCommandChoice(name="Performance", value="Performance"),
            ipy.SlashCommandChoice(name="Defense Log", value="Defense Log")
        ],
        opt_type=ipy.OptionType.STRING,
    )
    @ipy.slash_option(
        name="hidden",
        description="Make the bot response hidden or not",
        opt_type=ipy.OptionType.BOOLEAN
    )
    async def base_info(self, ctx: ipy.SlashContext, base_link: str, embed_type: str = "Performance",
                        hidden: bool = True):
        await ctx.defer(ephemeral=hidden)

        base = await find_base(base_link)
        if not base:
            await ctx.send(f"{ERROR_EMOJI} The base is not part of the helper's bases.", ephemeral=hidden)
            return

        if base.builder_id != str(ctx.author.id) and str(ctx.author.id) != str(self.bot.owner.id):
            await ctx.send(f"{ERROR_EMOJI} You may not access bases built by others.",
                           ephemeral=hidden)

            return

        guild = await member_guild(ctx)
        embed = construct_base_embed(base, embed_type, names=await base_embed_names(guild, base, embed_type))

        await ctx.send(embed=embed, ephemeral=hidden)

    @base_info.autocomplete(option_name="base_link")
    async def base_autocomplete(self, ctx: ipy.AutocompleteContext):
        bases = await BaseLayout.find_all().sort("_id").project(BaseExtractionAutocompleteRow).to_list()
        author_id = str(ctx.author.id)
        is_owner = author_id == str(self.bot.owner.id)

        choices = {}
        for base in bases:
            if not is_owner and base.builder_id != author_id:
                continue
            builder = _builder_choice_label(self.bot, ctx.guild, base.builder_id)
            short_id = str(base.id)[-6:]
            choices[f"{base.district} {builder} {short_id}".lower()] = {
                "name": f"{base.district} by {builder} ({short_id})"[:100],
                "value": str(base.id),
            }

        if not choices:
            return await ctx.send([])

        user_input = ctx.input_text or ""
        if not user_input:
            return await ctx.send(list(choices.values())[:25])

        returns = difflib.get_close_matches(
            user_input.lower(),
            choices.keys(),
            n=25,
            cutoff=0.15,
        )
        await ctx.send([choices[item] for item in returns])

    @base.subcommand(sub_cmd_name="add", sub_cmd_description="Add a base")
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    @ipy.slash_option(
        name="base_quality",
        description="The quality of the base",
        opt_type=ipy.OptionType.STRING,
        choices=BASE_QUALITY_CHOICES,
        required=True
    )
    @ipy.slash_option(
        name="base_ss",
        description="Screenshot of your first base",
        opt_type=ipy.OptionType.ATTACHMENT,
        required=False
    )
    @ipy.slash_option(
        name="builder",
        description="Builder of the base",
        opt_type=ipy.OptionType.USER
    )
    async def base_add(self, ctx: ipy.SlashContext, base_link: str, base_ss: ipy.Attachment | None = None,
                       base_quality: str = "Average",
                       builder: ipy.User = None):
        await ctx.defer(ephemeral=True)

        if not validators.url(base_link):
            await ctx.send(f"{ERROR_EMOJI} The link you have provided is invalid.", ephemeral=True)
            return

        district = parse_base_district(base_link)
        if district is None:
            await ctx.send(f"{ERROR_EMOJI} The link you have provided does not look like a Clash of "
                           f"Clans base link.", ephemeral=True)
            return

        # handle image upload
        token = secrets.token_hex(8)
        temp_path = f"temp/{token}.webp"

        downloaded = False
        try:
            if base_ss is not None:
                downloaded = await download_base_screenshot(self.bot, ctx, base_ss.url, temp_path)
            else:
                downloaded = await capture_base_screenshot(base_link, str(ctx.author.id), temp_path, ctx=ctx)
                if not downloaded:
                    await ctx.send(f"{ERROR_EMOJI} Screenshot unavailable. No base was changed.",
                                   ephemeral=True)
            if not downloaded:
                return
            file_msg = await self.bot.owner.send(file=ipy.File(temp_path), silent=True)
        except ipy.errors.HTTPException:
            if base_ss is not None:
                raise
            await ctx.send(f"{ERROR_EMOJI} The screenshot could not be uploaded. No base was changed.", ephemeral=True)
            return
        finally:
            if downloaded or os.path.exists(temp_path):
                await delete_file(temp_path)
        if not file_msg.attachments:
            await ctx.send(f"{ERROR_EMOJI} Something went wrong when uploading the image.", ephemeral=True)
            return

        # update database
        expiration_ts = datetime.now().timestamp() + 15 * 86400
        existing_base = await BaseLayout.find_one(BaseLayout.link == base_link)
        if existing_base:
            metadata = {
                "expiration_date": expiration_ts, "builder_id": str(builder.id) if builder else None,
                "quality": base_quality,
            }
            if existing_base.quality == "Private":
                metadata["normal_helper_onboarding"] = True
            await replace_source(existing_base, file_msg.attachments[0].url, district,
                                 attachment=attachment_identity(file_msg), metadata=metadata)
        else:
            new_base = BaseLayout(
                district=district,
                link=base_link,
                image_url=file_msg.attachments[0].url,
                records=[],
                expiration_date=expiration_ts,
                builder_id=str(builder.id) if builder else None,
                quality=base_quality,
                normal_helper_onboarding=True,
                image_attachment=attachment_identity(file_msg),
                fingerprint_extraction=ExtractionState(source_revision=0, pipeline_id=PIPELINE_ID),
            )
            await new_base.insert()

        await ctx.send(
            f"{SUCCESS_EMOJI} You have successfully added a base for `{district}`. Fingerprint extraction pending.",
            ephemeral=True,
        )

    @base.subcommand(sub_cmd_name="remove", sub_cmd_description="Remove a base")
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    @ipy.slash_option(
        name="base_link",
        description="The base link",
        opt_type=ipy.OptionType.STRING,
        required=True
    )
    async def base_remove(self, ctx: ipy.SlashContext, base_link: str):
        await ctx.defer(ephemeral=True)

        if not validators.url(base_link):
            await ctx.send(f"{ERROR_EMOJI} The link you have provided is invalid.", ephemeral=True)

            return

        base = await BaseLayout.find_one(BaseLayout.link == base_link)
        if not base:
            await ctx.send(missing_base_message(base_link), ephemeral=True)
            return

        used = await confirm_prompt(
            ctx, f"Are you sure that you would like to **remove** this {base.district} base? Its performance "
                 "stats are deleted.\n\n*Note: you cannot undo this action.*",
        )
        if used is None:
            return
        # Only the base the prompt named: a link changed while it was open means another base now owns it, and a
        # renewal (which moves the expiration, with or without a new link) means staff kept it on purpose.
        removed = await BaseLayout.get_pymongo_collection().delete_one(
            {"_id": base.id, "link": base.link, "expiration_date": base.expiration_date})
        if removed.deleted_count != 1:
            await used.edit_origin(content=f"{ERROR_EMOJI} This base changed after the confirmation opened. "
                                           "Nothing was removed.", components=[])
            return
        await clear_base_presets(base)

        await used.edit_origin(content=f"{SUCCESS_EMOJI} You have successfully removed a base for `{base.district}`.",
                               components=[])

    @base.subcommand(sub_cmd_name="renew", sub_cmd_description="Renew a base's expiration, with Helper or a new link")
    @ipy.max_concurrency(ipy.Buckets.USER, 1)
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    @ipy.slash_option(
        name="base_link",
        description="The stored base link",
        opt_type=ipy.OptionType.STRING,
        required=True,
    )
    @ipy.slash_option(
        name="new_base_link",
        description="A renewed link to store instead; leave blank for Helper to preserve the current one",
        opt_type=ipy.OptionType.STRING,
        required=False,
    )
    async def base_renew(self, ctx: ipy.SlashContext, base_link: str, new_base_link: str | None = None) -> None:
        if new_base_link is None:
            await helper_preserve.autorenew_base(self, ctx, base_link)
            return
        await ctx.defer(ephemeral=True)
        new_link = new_base_link.strip()
        base = await BaseLayout.find_one(BaseLayout.link == base_link)
        if not base:
            await ctx.send(missing_base_message(base_link), ephemeral=True)
            return
        if error := renewal_link_error(base_link, new_link):
            await ctx.send(f"{ERROR_EMOJI} {error}", ephemeral=True)
            return
        if not await renew_base_link(base, new_link):
            await ctx.send(f"{ERROR_EMOJI} This base was already renewed. Nothing changed.", ephemeral=True)
            return
        renewed = f"{SUCCESS_EMOJI} You have successfully renewed a base for `{base.district}`."
        # The renewal is stored; a log that cannot be posted must not hide that.
        try:
            await self.send_base_renewal_log(base)
        except ipy.errors.HTTPException:
            logging.exception("Base %s was renewed but its renewal log was not posted", base.id)
            renewed += f"\n{IMPORTANT_EMOJI} Renewed, but the log could not be posted."
        await ctx.send(renewed, ephemeral=True)

    @base.subcommand(sub_cmd_name="edit", sub_cmd_description="Change a base's quality, builder, image or expiry")
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    @ipy.slash_option(
        name="base_link",
        description="Select a base or paste its link",
        opt_type=ipy.OptionType.STRING,
        autocomplete=True,
        required=True
    )
    @ipy.slash_option(
        name="quality",
        description="The quality of the base",
        opt_type=ipy.OptionType.STRING,
        choices=BASE_QUALITY_CHOICES,
    )
    @ipy.slash_option(
        name="builder",
        description="Builder of the base; choosing a bot clears the builder",
        opt_type=ipy.OptionType.USER,
    )
    @ipy.slash_option(
        name="image_link",
        description="A new image of the base",
        opt_type=ipy.OptionType.STRING,
    )
    @ipy.slash_option(
        name="recapture_image",
        description="Take a new screenshot of the base",
        opt_type=ipy.OptionType.BOOLEAN,
    )
    @ipy.slash_option(
        name="expired",
        description="Mark the base as expired now",
        opt_type=ipy.OptionType.BOOLEAN,
    )
    async def base_edit(self, ctx: ipy.SlashContext, base_link: str, quality: str | None = None,
                        builder: ipy.User | None = None, image_link: str | None = None,
                        recapture_image: bool = False, expired: bool = False):
        await ctx.defer(ephemeral=True)

        if quality is None and builder is None and image_link is None and not recapture_image and not expired:
            await ctx.send(f"{ERROR_EMOJI} Choose at least one field to change.", ephemeral=True)
            return
        if image_link is not None and recapture_image:
            await ctx.send(f"{ERROR_EMOJI} Choose either `image_link` or `recapture_image`, not both.", ephemeral=True)
            return
        if image_link is not None and "ephemeral-attachments" in image_link.split("/"):
            await ctx.send(f"{ERROR_EMOJI} The attachment link is marked as ephemeral.", ephemeral=True)
            return
        base = await find_base(base_link)
        if not base:
            await ctx.send(missing_base_message(base_link), ephemeral=True)
            return

        changes: dict[str, object] = {}
        lines = []
        if quality is not None:
            changes["quality"] = quality
            if base.quality == "Private":
                changes["normal_helper_onboarding"] = True
            lines.append(f"**Quality:** {base.quality} → {quality}")
        if builder is not None:
            builder_id = None if builder.bot else str(builder.id)
            changes["builder_id"] = builder_id
            lines.append(f"**Builder:** {_mention(base.builder_id)} → {_mention(builder_id)}")
        if expired:
            changes["expiration_date"] = datetime.now().timestamp()
            lines.append(f"**Expires:** <t:{int(base.expiration_date)}:R> → now")

        if image_link is not None or recapture_image:
            file_msg = await self._upload_base_image(ctx, base, image_link)
            if file_msg is None:
                return
            try:
                # One conditional write, so the fields never land without the image or the image without them.
                await replace_source(base, file_msg.attachments[0].url, base.district,
                                     attachment=attachment_identity(file_msg), metadata=changes)
            except FingerprintError as error:
                await ctx.send(f"{ERROR_EMOJI} {error} Nothing was changed.", ephemeral=True)
                return
            lines.append("**Image:** replaced. Fingerprint extraction pending.")
        else:
            updated = await base.get_pymongo_collection().update_one(
                {"_id": base.id, "link": base.link}, {"$set": changes},
            )
            if updated.matched_count == 0:
                await ctx.send(f"{ERROR_EMOJI} This base changed or was removed. Nothing was changed.",
                               ephemeral=True)
                return

        await ctx.send(f"{SUCCESS_EMOJI} The `{base.district}` base was updated.\n" + "\n".join(lines),
                       ephemeral=True)

    @base_edit.autocomplete(option_name="base_link")
    async def base_edit_autocomplete(self, ctx: ipy.AutocompleteContext):
        await self.base_autocomplete(ctx)

    async def _upload_base_image(self, ctx: ipy.SlashContext, base: BaseLayout,
                                 image_link: str | None) -> ipy.Message | None:
        """Download `image_link` or recapture the base, then keep it in the owner's DMs; None once replied."""
        with tempfile.TemporaryDirectory(prefix="base-screenshot-") as directory:
            temp_path = os.path.join(directory, "image")
            if image_link is not None:
                downloaded = await download_base_screenshot(self.bot, ctx, image_link, temp_path)
            else:
                downloaded = await capture_base_screenshot(
                    base.link, str(ctx.author.id), temp_path, ctx=ctx, keep_secret=base.quality == "Private",
                )
                if not downloaded:
                    await ctx.send(f"{ERROR_EMOJI} Screenshot unavailable. Nothing was changed.", ephemeral=True)
            if not downloaded:
                return None
            try:
                file_msg = await self.bot.owner.send(file=ipy.File(temp_path), silent=True)
            except ipy.errors.HTTPException:
                if image_link is not None:
                    raise
                await ctx.send(f"{ERROR_EMOJI} The screenshot could not be uploaded. Nothing was changed.",
                               ephemeral=True)
                return None
        if not file_msg.attachments:
            await ctx.send(f"{ERROR_EMOJI} Something went wrong when uploading the image. Nothing was changed.",
                           ephemeral=True)
            return None
        return file_msg

    @ipy.Task.create(ipy.IntervalTrigger(hours=24))
    async def base_expiration_warning(self):
        now = int(datetime.now().timestamp())
        warning_threshold = now + (3 * 86400)
        expiring_bases = await BaseLayout.find(
            BaseLayout.expiration_date <= warning_threshold
        ).to_list()

        warning_thread = await self.bot.fetch_channel(BASE_RENEWAL_THREAD)
        warned = False
        for base in expiring_bases:
            renew_button = ipy.Button(
                style=ipy.ButtonStyle.GRAY,
                label="Renew",
                custom_id="renew_base_button",
                emoji=ipy.PartialEmoji(name="🔄")
            )

            ts = ipy.Timestamp.fromtimestamp(base.expiration_date).format(ipy.TimestampStyles.RelativeTime)
            embed = ipy.Embed(
                title=f"**{base.district} Base Expiring Soon**",
                description=f"Expired {ts}" if base.expiration_date < now else f"Expires {ts}",
                fields=[
                    ipy.EmbedField(
                        name="**Old Base Link**",
                        value=format_base_link(base.link)
                    )
                ],
                footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
                color=embed_color()
            )
            embed.set_image(base.image_url)

            try:
                await warning_thread.send(embed=embed, components=renew_button)
                warned = True
                await helper_preserve.automatically_renew_base(self, base, str(self.bot.user.id))
            except ipy.errors.HTTPException:
                logging.exception("Unable to warn or renew expiring base %s", base.id)
                continue

        if warned:
            await warning_thread.send(LINE_SEPERATOR_GIF)

    @ipy.component_callback("renew_base_button")
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    async def base_renew_button(self, ctx: ipy.ComponentContext):
        old_link = extract_base_link(ctx.message.embeds[0].fields[0].value)
        existing_base = await BaseLayout.find_one(BaseLayout.link == old_link)
        if not existing_base:
            await ctx.edit_origin(content=f"{IMPORTANT_EMOJI} This base was already renewed or removed.",
                                  components=utils.misc_utils.disable_components(*ctx.message.components))
            return

        modal = ipy.Modal(
            ipy.ParagraphText(
                label="Insert the renewed base link here",
                max_length=200,
                placeholder="Please make sure that the renewed link is correct!",
                custom_id="renewed_link",
                required=False
            ),
            title="Base Renew Modal",
            custom_id="renew_base_modal",
        )

        await ctx.send_modal(modal)

    @ipy.modal_callback("renew_base_modal")
    @ipy.check(has_any(ipy.has_any_role(*LVL1_ROLES), has_any_id(*WHITELISTED_STAFFS)))
    async def base_renew_modal(self, ctx: ipy.ModalContext, **response):
        # The form is opened from the public reminder, and the reminder shows the outcome.
        await ctx.defer(edit_origin=True)

        old_link = extract_base_link(ctx.message.embeds[0].fields[0].value)
        new_link = response.get("renewed_link", "").strip()
        # An empty field extends the expiry and keeps the current link.
        if new_link and (error := renewal_link_error(old_link, new_link)):
            await reply_privately(ctx, f"{ERROR_EMOJI} {error}")
            return

        base = await BaseLayout.find_one(BaseLayout.link == old_link)
        if not base:
            await reply_privately(ctx, f"{ERROR_EMOJI} The original base could not be found "
                                       f"(it may have been deleted).")
            return
        if not await renew_base_link(base, new_link or None):
            await reply_privately(ctx, f"{ERROR_EMOJI} This base was already renewed. Nothing changed.")
            return

        embed = ctx.message.embeds[0]
        expires = ipy.Timestamp.fromtimestamp(base.expiration_date).format(ipy.TimestampStyles.RelativeTime)
        embed.description = f"Expires {expires}"
        if new_link:
            embed.add_field(name="**New Base Link**", value=format_base_link(new_link))
        else:
            embed.add_field(name="**Expiry Extended**", value="The base link is unchanged.")
        await ctx.edit(ctx.message, embeds=[embed],
                       components=utils.misc_utils.disable_components(*ctx.message.components))
        await self.send_base_renewal_log(base)

    async def warm_builder_names(self) -> None:
        names = _builder_names(self.bot)
        rows = await BaseLayout.find_all().project(BaseAutocompleteRow).to_list()
        guild = self.bot.get_guild(MAIN_GUILD)
        for row in rows:
            builder_id = str(row.builder_id) if row.builder_id else None
            if not builder_id or builder_id in names:
                continue
            cached = guild.get_member(builder_id) if guild is not None else None
            if cached is None:
                cached = self.bot.get_user(builder_id)
            name = _cached_user_name(cached)
            if name:
                names[builder_id] = name
                continue
            user = await self.bot.fetch_user(builder_id)
            name = _cached_user_name(user)
            if name:
                names[builder_id] = name
            await anyio.sleep(0.1)
