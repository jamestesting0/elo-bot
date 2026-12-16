"""Shared pytest fixtures for fast, isolated offline unit and integration runs."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from elo_bot.discord import message_edits


async def _instant_sleep(_delay: float) -> None:
    return None


@pytest.fixture(autouse=True)
def _fast_message_edit_throttle():
    """Avoid real 1.1s Discord channel-edit sleeps on mocked messages and prevent bucket leaks across tests.

    Tests that explicitly verify throttling (`test_message_edits.py`, `test_stored_message_edit_throttling.py`,
    `test_result_publication_retry.py`) override `_now` and `_sleep` in their own `setUp`.
    """
    message_edits._CHANNEL_MESSAGE_EDIT_STATE.clear()
    with patch.object(message_edits, "_sleep", new=_instant_sleep):
        yield
    message_edits._CHANNEL_MESSAGE_EDIT_STATE.clear()
