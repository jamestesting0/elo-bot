"""Visual review screens: the payloads EloBot sends, built from test fixtures and rendered offline by Helio.

A screen is plain Discord API JSON plus what a render needs and Discord would supply (names, the clock, the
bot's avatar). Fixture data only: the repository is public, so the renders are too.
"""
from datetime import UTC, datetime
from io import BytesIO, IOBase
import os
from pathlib import Path

import interactions as ipy
from interactions.models.discord.message import process_message_payload

from elo_bot.config.presentation import ASSETS_URL

NOW = datetime(2026, 12, 7, 12, tzinfo=UTC).isoformat()
BOT = {"name": "Elo Bot", "avatar": "assets/images/elo-bot.png"}
# Image URLs under this prefix are read from the reviewed tree, since ASSETS_URL always serves main.
LOCAL_ASSETS = {ASSETS_URL + "/": "assets/images/"}
# Send arguments a screen keeps; any other one would be dropped silently, so it is refused instead.
SEND_OPTIONS = {"content", "embeds", "components", "allowed_mentions", "reply_to", "flags", "tts", "stickers",
                "attachments", "poll", "nonce", "enforce_nonce"}


def _file(upload) -> tuple[str, bytes]:
    if not isinstance(upload, ipy.File):
        raise TypeError(f"visual screens take ipy.File uploads, not {type(upload).__name__}")
    data = upload.file
    # Renders are public: anything but an in-memory buffer must be a file in the repository, named by its path.
    if not isinstance(data, BytesIO):
        source = getattr(data, "name", None) if isinstance(data, IOBase) else data
        inside = isinstance(source, str | bytes | Path) and Path(os.fsdecode(source)).resolve().is_relative_to(
            Path.cwd().resolve())
        if not inside:
            raise ValueError(f"visual screen file {source!r} is outside the repository or has no path")
    if isinstance(data, IOBase):
        data.seek(0)
        return upload.file_name, data.read()
    return upload.file_name, Path(data).read_bytes()


def screen(title: str, where: str, *, call=None, modal: ipy.Modal | None = None, files=(), ephemeral: bool = False,
           invoked: dict | None = None, names: dict[str, str] | None = None, **send_kwargs) -> dict:
    """One screen. ``call`` takes an AsyncMock's ``await_args`` for payloads built inside handlers;
    otherwise ``send_kwargs`` are ``ctx.send`` keyword arguments."""
    if call is not None:
        if len(call.args) > 1:
            raise TypeError("visual screens read only content positionally; pass the other send arguments by keyword")
        send_kwargs = {**dict(zip(("content",), call.args)), **call.kwargs}
    ephemeral = send_kwargs.pop("ephemeral", ephemeral)
    uploads = list(files)
    for key in ("file", "files"):
        value = send_kwargs.pop(key, None)
        uploads.extend(value if isinstance(value, list | tuple) else [value] if value is not None else [])
    if (embed := send_kwargs.pop("embed", None)) is not None:
        send_kwargs["embeds"] = [embed, *(send_kwargs.get("embeds") or [])]
    if send_kwargs.pop("suppress_embeds", False):
        send_kwargs["flags"] = int(send_kwargs.get("flags") or 0) | ipy.MessageFlags.SUPPRESS_EMBEDS
    if unknown := set(send_kwargs) - SEND_OPTIONS:
        raise TypeError(f"visual screens do not draw send arguments {sorted(unknown)}; extend tests/_visual.py")
    data = {"title": title, "where": where, "files": dict(map(_file, uploads)), "ephemeral": ephemeral,
            "names": names or {}, "now": NOW, "bot": BOT, "local_assets": LOCAL_ASSETS}
    if invoked is not None:
        data["invoked"] = invoked
    if modal is not None:
        data["modal"] = modal.to_dict()
    else:
        data["message"] = process_message_payload(**send_kwargs)
    return data
