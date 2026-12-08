"""Interaction tokens that can still edit an ephemeral panel.

Only an interaction token can edit an ephemeral message, and a component interaction answered with a modal has no
documented way to edit its message. So each panel keeps the token of the newest interaction whose initial response
drew it: the slash command's response (its `@original` is the panel) or a component or modal submission answered
with an update of the panel (its `@original` is the component's message).
"""
import time

import interactions as ipy

# Discord keeps an interaction token valid for 15 minutes; stop using one a minute early.
TOKEN_LIFETIME = 14 * 60

_tokens: dict[int, tuple[str, float]] = {}


def _now() -> float:
    return time.monotonic()


def _prune(now: float) -> None:
    for message_id in [message_id for message_id, (_, expires_at) in _tokens.items() if expires_at <= now]:
        del _tokens[message_id]


def remember_panel_token(message_id: int | str, token: str) -> None:
    now = _now()
    _prune(now)
    _tokens[int(message_id)] = (token, now + TOKEN_LIFETIME)


def remember_updated_panel(ctx: ipy.ComponentContext | ipy.ModalContext) -> None:
    """Call once `ctx`'s initial response updated its own ephemeral message."""
    message = ctx.message
    if message is not None and message.flags & ipy.MessageFlags.EPHEMERAL:
        remember_panel_token(message.id, ctx.token)


def panel_token(message_id: int | str) -> str | None:
    _prune(_now())
    entry = _tokens.get(int(message_id))
    return entry[0] if entry else None
