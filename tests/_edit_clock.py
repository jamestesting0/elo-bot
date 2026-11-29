from unittest import TestCase
from unittest.mock import patch

from elo_bot.discord import message_edits


class FakeEditClock:
    """Virtual time for the per-channel Discord edit throttle.

    The throttle allows 4 edits per 1.1 s on one channel. MagicMock messages all report channel id 1
    (``int(MagicMock())``), so a test that edits more than four times would otherwise wait out the real window.
    A throttle wait advances this clock instead of sleeping; the edit order and spacing stay the same.
    """

    def __init__(self, test: TestCase) -> None:
        self.now = 0.0
        self.waits: list[float] = []
        test.enterContext(patch.object(message_edits, "_now", new=lambda: self.now))
        test.enterContext(patch.object(message_edits, "_sleep", new=self._sleep))

    async def _sleep(self, delay: float) -> None:
        self.waits.append(delay)
        self.now += delay
