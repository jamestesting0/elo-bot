import unittest
from io import BytesIO
from pathlib import Path

import interactions as ipy
from interactions.api.http.http_client import HTTPClient

from elo_bot.discord.files import memory_file

PACKAGE = Path(__file__).resolve().parents[1] / "elo_bot"


def uploaded_bytes(file: ipy.File) -> bytes:
    """The file part of one request attempt; interactions.py builds it again for every retry."""
    form = HTTPClient._process_payload({"embeds": []}, [file])
    return next(value for options, _headers, value in form._fields if options["name"] == "files[0]")


class TestMemoryUploads(unittest.TestCase):
    def test_a_retried_request_uploads_the_whole_file_again(self):
        # A 429 or 5xx retry of the bracket edit uploaded an empty bracket.png, so the post showed no image.
        image = b"\x89PNG bracket"
        self.assertEqual(uploaded_bytes(ipy.File(BytesIO(image), file_name="bracket.png")), image)
        plain = ipy.File(BytesIO(image), file_name="bracket.png")
        uploaded_bytes(plain)
        self.assertEqual(uploaded_bytes(plain), b"", "interactions.py no longer re-reads uploads; revisit memory_file")

        file = memory_file(image, "bracket.png")
        self.assertEqual([uploaded_bytes(file), uploaded_bytes(file)], [image, image])
        self.assertEqual(file.file_name, "bracket.png")

    def test_in_memory_uploads_go_through_memory_file(self):
        offenders = [path.relative_to(PACKAGE.parent).as_posix() for path in sorted(PACKAGE.rglob("*.py"))
                     if path.name != "files.py"
                     and "BytesIO" in (text := path.read_text(encoding="utf-8")) and "ipy.File(" in text]
        self.assertEqual(offenders, [])
