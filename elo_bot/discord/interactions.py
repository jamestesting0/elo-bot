import logging
from collections.abc import Collection
from typing import Self

import interactions as ipy
from interactions.models.discord.message import process_message_payload

from elo_bot.config.emojis import CROSS_EMOJI, ERROR_EMOJI, IMPORTANT_EMOJI, TICK_EMOJI
from elo_bot.config.ids import LVL3_ROLES

PROMPT_TIMEOUT_SECONDS = 180


class RoleSnapshotComponentContext(ipy.ComponentContext):
    """A component click that keeps the role IDs its own payload carried.

    interactions.py keeps one cached Member per user and updates it in place from every later interaction, so the
    cached member cannot say which roles the user had when this click happened.
    """
    payload_role_ids: frozenset[int] = frozenset()

    @classmethod
    def from_dict(cls, client: ipy.Client, payload: dict) -> Self:
        # Read first: building the cached member consumes the payload's role list.
        roles = frozenset(int(role) for role in (payload.get("member") or {}).get("roles", ()))
        instance = super().from_dict(client, payload)
        instance.payload_role_ids = roles
        return instance


def payload_roles(ctx: ipy.BaseContext) -> frozenset[int] | None:
    """The role IDs `ctx`'s own payload carried, or None when they were not recorded."""
    roles = getattr(ctx, "payload_role_ids", None)
    return roles if isinstance(roles, frozenset) else None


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
        ctx: ipy.InteractionContext, text: str, *, confirm_label: str = "Confirm", roles: Collection[int] = (),
) -> ipy.ComponentContext | None:
    """Ask the user to confirm in one private prompt that Cancel and expiry close in place.

    Returns the Confirm click, deferred so the caller writes the outcome into the prompt with `edit_origin`.
    The prompt is private, so only the user who opened it can press its buttons. For a component, `roles` are the
    roles that allowed the action: the opening click must have had one, and Confirm must still have them all.
    """
    cancel = ipy.Button(style=ipy.ButtonStyle.DANGER, label="Cancel", emoji=CROSS_EMOJI,
                        custom_id=f"prompt_cancel|{ctx.id}")
    confirm = ipy.Button(style=ipy.ButtonStyle.SUCCESS, label=confirm_label, emoji=TICK_EMOJI,
                         custom_id=f"prompt_confirm|{ctx.id}")
    row = ipy.ActionRow(cancel, confirm)
    held = payload_roles(ctx)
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
    # The checks passed when the prompt opened; a role lost while it was open must still stop the action. A slash
    # command re-runs its checks; a component has none registered, so the roles each click's own payload carried
    # are compared, never the cached member.
    if not (await _still_permitted(ctx.command, used) if isinstance(ctx, ipy.SlashContext)
            else _kept_roles(held, payload_roles(used), roles)):
        await used.edit_origin(content=f"{ERROR_EMOJI} You do not have permission to run this command!",
                               components=[])
        return None
    await used.defer(edit_origin=True)
    return used


def _kept_roles(held: frozenset[int] | None, current: frozenset[int] | None, required: Collection[int]) -> bool:
    """Whether the Confirm click kept every permission role the opening click had; unknown roles never pass, and
    with `required` roles an opening click without one never passes."""
    if held is None or current is None:
        return False
    if required and not held & set(required):
        return False
    return held & {*LVL3_ROLES, *required} <= current


async def _still_permitted(command: ipy.BaseCommand | None, used: ipy.ComponentContext) -> bool:
    """Run the command's own checks, and its extension's, against the Confirm click's member."""
    if not isinstance(command, ipy.BaseCommand):
        return True
    checks = [*command.checks, *(command.extension.extension_checks if command.extension else [])]
    for check in checks:
        if not await check(used):
            return False
    return True
