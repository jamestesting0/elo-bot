import logging
import os
from pathlib import Path

import aiohttp
from PIL import Image, UnidentifiedImageError

from elo_bot.integrations.files import finish_in_thread


async def download_file(url: str, filename: str) -> bool:
    """Download to `filename`; a file this call wrote only remains when it returns True."""
    written = False
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                if response.status != 200:
                    return False

                with open(filename, 'wb') as f:
                    written = True
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        f.write(chunk)

        if await finish_in_thread(_compress_large_image, filename):
            return True
    except BaseException:
        if written:
            _remove_download(filename)
        raise
    _remove_download(filename)
    return False


def _remove_download(filename: str) -> None:
    try:
        Path(filename).unlink(missing_ok=True)
    except OSError:
        logging.exception("Failed to remove download %s", filename)


def _compress_large_image(filename: str) -> bool:
    max_size = 10 * 1024 * 1024

    if os.path.getsize(filename) > max_size:
        try:
            with Image.open(filename) as img:
                quality = 90
                # save as webp
                img.save(filename, "WEBP", quality=quality, optimize=True)

                # if still over 10MB, keep reducing quality
                while os.path.getsize(filename) > max_size and quality > 20:
                    quality -= 10
                    img.save(filename, "WEBP", quality=quality, optimize=True)

            return True
        except (OSError, IOError, UnidentifiedImageError):
            return False

    return True
