"""Interaction tokens that can still edit an ephemeral panel.

Only an interaction token can edit an ephemeral message, and a component interaction answered with a modal has no
documented way to edit its message. So each panel keeps the token of the newest interaction whose initial response
drew it: the slash command's response (its `@original` is the panel) or a component or modal submission answered
with an update of the panel (its `@original` is the component's message).

A redraw that waits on Discord can land after a newer one, so a panel's redraws also claim a number in order;
a claim superseded while its redraw waited is skipped. A redraw already sent is not recalled, so the panel's edits
also hold its edit lock: a newer edit waits until an older one in flight has landed.
"""
import itertools
import time
from weakref import WeakValueDictionary

import anyio
import interactions as ipy

# Discord keeps an interaction token valid for 15 minutes; stop using one a minute early.
TOKEN_LIFETIME = 14 * 60

_tokens: dict[int, tuple[str, float]] = {}
_claims = itertools.count(1)
_latest_claims: dict[int, tuple[int, float]] = {}
_edit_locks: WeakValueDictionary[int, anyio.Lock] = WeakValueDictionary()


def _now() -> float:
    return time.monotonic()


def _prune(now: float) -> None:
    for store in (_tokens, _latest_claims):
        for message_id in [message_id for message_id, (_, expires_at) in store.items() if expires_at <= now]:
            del store[message_id]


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


def claim_redraw(message_id: int | str) -> int:
    """Claim the panel's next redraw; any earlier claim is superseded."""
    now = _now()
    _prune(now)
    claim = next(_claims)
    _latest_claims[int(message_id)] = (claim, now + TOKEN_LIFETIME)
    return claim


def is_latest_redraw(message_id: int | str, claim: int) -> bool:
    entry = _latest_claims.get(int(message_id))
    return entry is None or entry[0] == claim


def panel_edit_lock(message_id: int | str) -> anyio.Lock:
    """Held across each edit of the panel, so edits land in the order they were made."""
    return _edit_locks.setdefault(int(message_id), anyio.Lock())
