from unittest.mock import AsyncMock, MagicMock

import interactions as ipy


def track_acknowledgement(ctx):
    """Give a mocked context the acknowledgement flags interactions.py keeps, updated by `defer`.

    `reply_privately` routes by these flags, and `MagicMock(spec=...)` lacks them because the SDK sets them per
    instance. Call after the test has configured the context.
    """
    is_modal = isinstance(ctx, ipy.ModalContext)
    ctx.responded = False
    ctx.deferred = False
    if is_modal:
        ctx.edit_origin = False
    else:
        ctx.editing_origin = False

    def defer(*, edit_origin: bool = False, **_kwargs) -> None:
        ctx.deferred = True
        if is_modal:
            ctx.edit_origin = edit_origin
        else:
            ctx.editing_origin = edit_origin

    ctx.defer = AsyncMock(side_effect=defer)
    return ctx


PROMPT_ID = 7
PROMPT_CONFIRM, PROMPT_CANCEL = f"prompt_confirm|{PROMPT_ID}", f"prompt_cancel|{PROMPT_ID}"


def prompt_context(ctx, client):
    """Let a mocked context open `confirm_prompt`, whose buttons are keyed to `ctx.id` and which waits on `ctx.client`.

    Answer the prompt by returning a click with `PROMPT_CONFIRM` or `PROMPT_CANCEL` from `client.wait_for_component`.
    """
    ctx.client, ctx.id = client, PROMPT_ID
    return track_acknowledgement(ctx)


def private_reply_context(ctx):
    """Track acknowledgement and capture `reply_privately` follow-ups, which go through Discord's HTTP client."""
    ctx.client, ctx.token = MagicMock(), "token"
    ctx.client.http.post_followup = AsyncMock(return_value={"id": "1", "channel_id": "1"})
    return track_acknowledgement(ctx)


def private_reply(ctx) -> str:
    return ctx.client.http.post_followup.await_args.args[0]["content"]
