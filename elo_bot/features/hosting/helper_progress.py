from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager

import interactions as ipy
from interactions.models.discord.components import process_components


class HelperProgressEdits:
    """Remember successful poll edits for one progress message."""

    def __init__(self, content: str, components: ipy.Button | list[ipy.Button] | None = None) -> None:
        self._sent = (content, process_components(components))
        self._revision = 0

    @contextmanager
    def changing(self) -> Iterator[None]:
        """Invalidate the snapshot around a non-poll edit, including overlapping edits."""
        self._invalidate()
        try:
            yield
        finally:
            self._invalidate()

    def _invalidate(self) -> None:
        self._sent = None
        self._revision += 1

    async def edit(
            self,
            edit_message: Callable[..., Awaitable[ipy.Message | None]],
            message: ipy.Message,
            *,
            content: str,
            components: ipy.Button | list[ipy.Button] | None = None,
    ) -> None:
        payload = (content, process_components(components))
        if payload == self._sent:
            return
        revision = self._revision
        if components is None:
            edited = await edit_message(message, content=content)
        else:
            edited = await edit_message(message, content=content, components=components)
        if edited is not None and revision == self._revision:
            self._sent = payload
