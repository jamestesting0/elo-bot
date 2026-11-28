import asyncio
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import aiohttp

from elo_bot.integrations import http
from elo_bot.integrations.files import finish_in_thread
from elo_bot.integrations.http import download_file


def serve(session: MagicMock, chunks: list[bytes]) -> None:
    async def stream(_chunk_size):
        for chunk in chunks:
            yield chunk

    connection = session.return_value.__aenter__.return_value
    connection.get = MagicMock()
    response = connection.get.return_value.__aenter__.return_value
    response.status = 200
    response.content = MagicMock(iter_chunked=stream)


class TestDownloadFile(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_compression_finishes_before_the_download_is_removed(self) -> None:
        started, release, finished = threading.Event(), threading.Event(), threading.Event()
        removals = []

        def compress(filename: str) -> bool:
            started.set()
            release.wait(5)
            Path(filename).write_bytes(b"compressed")
            finished.set()
            return True

        def remove(filename: str) -> None:
            removals.append(finished.is_set())
            Path(filename).unlink(missing_ok=True)

        with TemporaryDirectory() as folder, patch("elo_bot.integrations.http.aiohttp.ClientSession") as session, \
                patch.object(http, "_compress_large_image", compress), patch.object(http, "_remove_download", remove):
            path = Path(folder) / "attachment.webp"
            serve(session, [b"image"])
            task = asyncio.create_task(download_file("https://example.invalid/attachment", str(path)))
            self.assertTrue(await asyncio.to_thread(started.wait, 5))

            task.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                async with asyncio.timeout(5):
                    await task

            # The file is removed only after the thread wrote its last byte, so nothing is left behind.
            self.assertEqual(removals, [True])
            self.assertFalse(path.exists())

    async def test_connection_failure_leaves_a_file_it_did_not_write(self) -> None:
        with TemporaryDirectory() as folder, patch("elo_bot.integrations.http.aiohttp.ClientSession") as session:
            path = Path(folder) / "attachment.webp"
            path.write_bytes(b"another request")
            session.return_value.__aenter__.return_value.get = MagicMock(
                side_effect=aiohttp.ClientConnectionError("refused"))
            with self.assertRaises(aiohttp.ClientConnectionError):
                await download_file("https://example.invalid/attachment", str(path))
            self.assertEqual(path.read_bytes(), b"another request")

    async def test_failed_compression_leaves_no_file(self) -> None:
        with TemporaryDirectory() as folder, patch("elo_bot.integrations.http.aiohttp.ClientSession") as session, \
                patch.object(http, "_compress_large_image", return_value=False):
            path = Path(folder) / "attachment.webp"
            serve(session, [b"not an image"])
            self.assertFalse(await download_file("https://example.invalid/attachment", str(path)))
            self.assertFalse(path.exists())

    async def test_interrupted_stream_removes_partial_file_and_surfaces_failure(self) -> None:
        error = aiohttp.ClientPayloadError("incomplete attachment")

        async def interrupted_stream(_chunk_size):
            yield b"partial data"
            raise error

        with TemporaryDirectory() as folder, patch("elo_bot.integrations.http.aiohttp.ClientSession") as session:
            path = Path(folder) / "attachment.webp"
            connection = session.return_value.__aenter__.return_value
            connection.get = MagicMock()
            response = connection.get.return_value.__aenter__.return_value
            response.status = 200
            response.content = MagicMock(iter_chunked=interrupted_stream)

            with self.assertRaises(aiohttp.ClientPayloadError) as raised:
                await download_file("https://example.invalid/attachment", str(path))

            self.assertIs(raised.exception, error)
            self.assertFalse(path.exists())


class TestFinishInThread(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_cancellation_still_waits_for_the_last_write(self) -> None:
        started, release = threading.Event(), threading.Event()
        order = []

        def work() -> None:
            started.set()
            release.wait(5)
            order.append("written")

        async def caller() -> None:
            try:
                await finish_in_thread(work)
            finally:
                order.append("cleanup")

        existing = asyncio.all_tasks()
        outer = asyncio.create_task(caller())
        self.assertTrue(await asyncio.to_thread(started.wait, 5))
        # Shutdown (asyncio.run) cancels every task; the thread work must not be one of them.
        self.assertEqual(asyncio.all_tasks() - existing, {outer})

        outer.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await outer
        self.assertEqual(order, ["written", "cleanup"])
