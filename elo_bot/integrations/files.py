import asyncio
import contextlib
import functools
import json
import logging
import os
from collections.abc import Callable

import aiofiles


async def finish_in_thread[T](work: Callable[..., T], *args: object) -> T:
    """Run blocking file work off the event loop; a cancelled caller still waits for the thread to finish.

    A worker thread cannot be stopped, so returning early on cancellation would let the caller's cleanup
    delete a file the thread is still writing. The executor future is awaited directly rather than through
    a task, because shutdown cancels every task (`asyncio.run`) but never a plain executor future.
    """
    future = asyncio.get_running_loop().run_in_executor(None, functools.partial(work, *args))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({future})
        if not future.cancelled() and (error := future.exception()) is not None:
            logging.error("File work failed after its caller was cancelled", exc_info=error)
        raise


async def delete_file(file_path: str):
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, os.remove, file_path)


async def discard_file(file_path: str) -> None:
    """Remove a scratch file during cleanup without letting a cleanup failure replace the caller's outcome."""
    try:
        await delete_file(file_path)
    except FileNotFoundError:
        pass
    except OSError:
        logging.exception("Could not remove scratch file %s", file_path)


async def read_json(file_name: str, dir_path: str = "data/"):
    for i in range(3):
        try:
            async with aiofiles.open(f"{dir_path}{file_name}", 'r') as file:
                data = await file.read()
                return json.loads(data)
        except json.decoder.JSONDecodeError:
            await asyncio.sleep(0.1)


async def write_json(file_name: str, data, dir_path: str = "data/"):
    async with aiofiles.open(f"{dir_path}{file_name}", 'w') as file:
        await file.write(json.dumps(data, indent=4))
