import asyncio
import importlib
import json
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import interactions as ipy

from tests._visual import screen


def catalog() -> dict:
    screens = {}
    for path in sorted(Path(__file__).parent.glob("_visual_*.py")):
        for key, build in importlib.import_module(f"tests.{path.stem}").SCREENS.items():
            if key in screens:
                raise AssertionError(f"visual screen {key} is defined twice")
            screens[key] = build
    return screens


def serialized(data: dict) -> str:
    return json.dumps({**data, "files": {name: content.hex() for name, content in data["files"].items()}},
                      sort_keys=True)


class TestVisualCatalog(unittest.TestCase):
    def test_every_screen_builds_serializes_and_is_deterministic(self):
        # A screen that rots, or differs between two builds, would show as changed on every pull request.
        screens = catalog()
        self.assertTrue(screens)
        for key, build in screens.items():
            with self.subTest(screen=key):
                first = build()
                self.assertEqual(sum(part in first for part in ("message", "modal")), 1)
                self.assertEqual(serialized(first), serialized(build()))

    async def _sent(self, *args, **kwargs) -> dict:
        send = AsyncMock()
        await send(*args, **kwargs)
        return screen("t", "w", call=send.await_args)

    def test_a_captured_send_keeps_what_discord_would_show(self):
        # A dropped positional text or send option would render a changed message as unchanged.
        sent = asyncio.run(self._sent("Visible text", suppress_embeds=True, ephemeral=True))
        self.assertEqual((sent["message"]["content"], sent["message"]["flags"] & 4, sent["ephemeral"]),
                         ("Visible text", 4, True))
        with self.assertRaisesRegex(TypeError, "delete_after"):
            asyncio.run(self._sent("x", delete_after=5))

    def test_uploads_read_from_disk_must_come_from_the_repository(self):
        # The renders are published on GitHub; a file from elsewhere on the machine must never reach them.
        with open("/etc/hostname", "rb") as outside, os.fdopen(os.open("/etc/hostname", os.O_RDONLY), "rb") as raw:
            for upload in (ipy.File("/etc/hostname"), ipy.File(outside, file_name="hostname"),
                           ipy.File(raw, file_name="hostname")):  # a descriptor's name is an int, not a path
                with self.subTest(upload=type(upload.file).__name__), self.assertRaisesRegex(ValueError, "outside"):
                    screen("t", "w", content="x", files=[upload])
        with open("assets/images/elo-bot.png", "rb") as inside:
            self.assertIn("elo-bot.png", screen("t", "w", content="x", files=[ipy.File(inside, file_name="elo-bot.png")])["files"])
