"""In-memory uploads.

interactions.py reads an upload again on every attempt of a request and retries rate-limited (429) and failed
(500/502/504) requests. A plain ``BytesIO`` is exhausted by the first attempt, so a retry uploaded an empty
file and the post lost its image.
"""
from io import BytesIO

import interactions as ipy


class _RereadableBytes(BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0:
            self.seek(0)
        return super().read(size)


def memory_file(data: bytes, file_name: str) -> ipy.File:
    """An upload every attempt of a request sends in full."""
    return ipy.File(_RereadableBytes(data), file_name=file_name)
