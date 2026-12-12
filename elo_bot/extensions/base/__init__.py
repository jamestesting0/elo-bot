import asyncio
import logging

import anyio

import interactions as ipy
from elo_bot.config.ids import BOT_ID
from elo_bot.config.settings import HELPER_API_BASE_URL, HELPER_API_KEY
from elo_bot.features.bases.fingerprints.search import SearchSessions
from elo_bot.extensions.base import groups
from elo_bot.extensions.base.extraction import BaseExtractionCommands
from elo_bot.extensions.base.search import BaseSearchCommands
from elo_bot.extensions.base.submissions import BaseSubmissionCommands
from elo_bot.extensions.base.manage import BaseManagementCommands
from elo_bot.extensions.base.listing import BaseListCommands
from elo_bot.extensions.base.review import BaseReviewCommands
from elo_bot.features.bases.layouts.review_ui import ReviewSession
from elo_bot.features.bases.layouts.ratings import BaseRatings
from elo_bot.extensions.base.private import PrivateBaseCommands
from elo_bot.extensions.base.leaderboard import BaseLeaderboardCommands



class BaseCommands(BaseExtractionCommands, BaseSearchCommands, BaseSubmissionCommands, BaseManagementCommands, BaseListCommands, BaseReviewCommands, PrivateBaseCommands, BaseLeaderboardCommands, ipy.Extension):
    # Class attributes so interactions.py registers the command and its groups with this extension.
    base = groups.base
    private_group = groups.private_group
    fingerprint_group = groups.fingerprint_group

    def __init__(self, bot):
        self.bot: ipy.Client = bot
        self.helper_api_base_url = HELPER_API_BASE_URL
        self.helper_api_key = HELPER_API_KEY
        self._review_locks: dict[int, anyio.Lock] = {}
        self._similarity = SearchSessions()
        self._tier_reviews: dict[str, ReviewSession] = {}
        self._base_ratings = BaseRatings()
        self._review_delivery_lock = anyio.Lock()
        self._review_delivery_cursor: str | None = None
        self._review_refresh_cursor = None
        self._review_refresh_retry_after: dict[str, float] = {}
        self._builder_names_task: asyncio.Task[None] | None = None






























































    @staticmethod
    def _log_builder_names_failure(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logging.error("Unable to warm base builder names", exc_info=error)

    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        print("➤ Base commands loaded")
        self._builder_names_task = asyncio.create_task(self.warm_builder_names())
        self._builder_names_task.add_done_callback(self._log_builder_names_failure)
        self.bot.base_fingerprints.start()
        self.refresh_similarity_buttons.start()

        self.base_expiration_warning.start()
        if int(self.bot.user.id) == BOT_ID:
            try:
                await self.base_expiration_warning()
            except Exception:
                logging.exception("Initial base expiration warning failed; periodic warnings remain scheduled")
