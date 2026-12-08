import logging

import interactions as ipy
from interactions.models.discord.message import process_message_payload

from elo_bot.config.emojis import CROSS_EMOJI, ERROR_EMOJI, IMPORTANT_EMOJI, TICK_EMOJI
from elo_bot.config.ids import LVL3_ROLES

PROMPT_TIMEOUT_SECONDS = 180


def _awaits_origin_edit(ctx: ipy.InteractionContext) -> bool:
    if ctx.responded or not ctx.deferred:
        return False
    match ctx:
        case ipy.ComponentContext():
            return ctx.editing_origin
        case ipy.ModalContext():
            return ctx.edit_origin
    return False


async def reply_privately(
        ctx: ipy.InteractionContext, content: str | None = None, *,
        embeds: list[ipy.Embed] | None = None,
        components: list[ipy.ActionRow] | None = None,
) -> ipy.Message:
    """Answer only the user who clicked, whatever the interaction was acknowledged with.

    After `defer(edit_origin=True)`, interactions.py's `ctx.send` edits the clicked message instead of replying,
    so a refusal would overwrite a public match message. A follow-up reply is private in every state.
    """
    if not _awaits_origin_edit(ctx):
        return await ctx.send(content, embeds=embeds, components=components, ephemeral=True)
    payload = process_message_payload(content=content, embeds=embeds, components=components,
                                      flags=ipy.MessageFlags.EPHEMERAL)
    data = await ctx.client.http.post_followup(payload, ctx.client.app.id, ctx.token)
    return ctx.client.cache.place_message_data(data)


async def refuse_other_user(ctx: ipy.ComponentContext) -> None:
    """Answer a click on another user's control, which Discord would otherwise show as "This interaction failed".

    A failed reply is logged rather than raised: callers wait for clicks inside the owner's running flow.
    """
    try:
        await ctx.send(f"{ERROR_EMOJI} You cannot interact with another user's components.", ephemeral=True)
    except ipy.errors.HTTPException:
        logging.exception("Unable to refuse a click by user %s", ctx.author.id)


async def confirm_prompt(
        ctx: ipy.InteractionContext, text: str, *, confirm_label: str = "Confirm",
) -> ipy.ComponentContext | None:
    """Ask the user to confirm in one private prompt that Cancel and expiry close in place.

    Returns the Confirm click, deferred so the caller writes the outcome into the prompt with `edit_origin`.
    The prompt is private, so only the user who opened it can press its buttons.
    """
    cancel = ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=CROSS_EMOJI,
                        custom_id=f"prompt_cancel|{ctx.id}")
    confirm = ipy.Button(style=ipy.ButtonStyle.SUCCESS, label=confirm_label, emoji=TICK_EMOJI,
                         custom_id=f"prompt_confirm|{ctx.id}")
    row = ipy.ActionRow(cancel, confirm)
    # Read before any wait: interactions.py keeps one cached Member per user and updates it in place from each
    # interaction, so by Confirm time the first click's member object already shows the Confirm click's roles.
    held = _permission_roles(ctx.author)
    prompt = await reply_privately(ctx, text, components=[row])
    try:
        used = (await ctx.client.wait_for_component(
            components=row, messages=int(prompt.id), timeout=PROMPT_TIMEOUT_SECONDS,
        )).ctx
    except TimeoutError:
        await ctx.edit(prompt, content=f"{ERROR_EMOJI} Confirmation expired. Nothing changed.", components=[])
        return None
    if used.custom_id == cancel.custom_id:
        await used.edit_origin(content=f"{IMPORTANT_EMOJI} Cancelled. Nothing changed.", components=[])
        return None
    # The checks passed when the prompt opened; a role lost while it was open must still stop the action. The
    # Confirm click's member was refreshed from that click's own payload when it arrived. A slash command re-runs
    # its checks; a component has none registered, so it is stopped when the member lost any permission role the
    # first click had.
    if not (await _still_permitted(ctx.command, used) if isinstance(ctx, ipy.SlashContext)
            else held <= _permission_roles(used.author)):
        await used.edit_origin(content=f"{ERROR_EMOJI} You do not have permission to run this command!",
                               components=[])
        return None
    await used.defer(edit_origin=True)
    return used


def _permission_roles(author: ipy.User | ipy.Member) -> frozenset[int]:
    """The permission roles `author` has now, as a value later updates of the cached member cannot change."""
    if not isinstance(author, ipy.Member):
        return frozenset()
    return frozenset(role for role in LVL3_ROLES if author.has_role(role))


async def _still_permitted(command: ipy.BaseCommand | None, used: ipy.ComponentContext) -> bool:
    """Run the command's own checks, and its extension's, against the Confirm click's member."""
    if not isinstance(command, ipy.BaseCommand):
        return True
    checks = [*command.checks, *(command.extension.extension_checks if command.extension else [])]
    for check in checks:
        if not await check(used):
            return False
    return True
