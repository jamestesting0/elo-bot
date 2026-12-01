import asyncio  # noqa: ANYIO_OK - interactions.py runtime and the requested registry use asyncio locks
import logging
import anyio

import interactions as ipy
from pymongo.errors import PyMongoError
from elo_bot.config.ids import BOT_ID
from elo_bot.config.settings import HELPER_API_BASE_URL, HELPER_API_KEY
from elo_bot.db import ServerState
import coc
from datetime import datetime, timezone
from elo_bot.features.base_store.match_adapters import sync_base_store_slots
from elo_bot.extensions.match import groups
from elo_bot.extensions.match.queue import QueueCommands
from elo_bot.extensions.match.lifecycle import MatchLifecycleCommands
from elo_bot.extensions.match.stakes import MatchStakeCommands
from elo_bot.extensions.match.bases import MatchBaseCommands
from elo_bot.extensions.match.base_store import MatchBaseStoreCommands
from elo_bot.extensions.match.results import MatchResultCommands
from elo_bot.extensions.match.result_store import MatchResultStoreCommands
from elo_bot.extensions.match.hosting import MatchHostingCommands
from elo_bot.extensions.match.settings import MatchSettingsCommands
from elo_bot.extensions.match.dashboards import MatchDashboardTasks
from elo_bot.extensions.match.sequential import MatchSequentialCommands
from elo_bot.extensions.match.chat_reset import MatchChatResetCommands
from elo_bot.features.hosting.chat_reset import resume_chat_resets


class MatchCommands(QueueCommands, MatchLifecycleCommands, MatchStakeCommands, MatchBaseCommands, MatchBaseStoreCommands, MatchResultCommands, MatchResultStoreCommands, MatchHostingCommands, MatchSettingsCommands, MatchDashboardTasks, MatchSequentialCommands, MatchChatResetCommands, ipy.Extension):
    # Class attributes so interactions.py registers the /match command and its groups with this extension.
    base = groups.base
    base_group = groups.base_group
    war_group = groups.war_group
    set_group = groups.set_group
    result_group = groups.result_group
    helper_group = groups.helper_group

    def __init__(self, bot):
        self.bot: ipy.Client = bot
        self.helper_api_base_url = HELPER_API_BASE_URL
        self.helper_api_key = HELPER_API_KEY
        self._pending_match_thread_renames: dict[str, asyncio.Task[None]] = {}
        self._hosting_queue_embed_update_lock = asyncio.Lock()
        self._clan_availability_embed_update_lock = asyncio.Lock()
        self._match_publication_repair_lock = anyio.Lock()

    @property
    def coc_client(self) -> coc.Client:
        return self.bot.coc_client






































































































    @ipy.listen(ipy.events.Startup)
    async def on_start(self):
        try:
            await sync_base_store_slots(bot=self.bot)
        except (PyMongoError, ipy.errors.HTTPException):
            logging.exception("Unable to synchronize base store slots at startup")
        try:
            await resume_chat_resets(self, self.bot)
        except PyMongoError:
            logging.exception("Unable to resume clan chat resets at startup")
        print("➤ Match commands loaded")

        is_main_bot = int(self.bot.user.id) == BOT_ID
        if is_main_bot:
            await self.inactive_threads_delete()
            self.inactive_threads_delete.start()
        await self.auto_match_confirm()
        self.auto_match_confirm.start()
        await self.auto_match_cancel()
        self.auto_match_cancel.start()
        await self.match_confirmation_remind()
        self.match_confirmation_remind.start()
        await self.base_notify()
        self.base_notify.start()
        await self.host_notify()
        self.host_notify.start()
        await self.match_data_clean_up()
        self.match_data_clean_up.start()
        await self.repair_match_publications()
        self.repair_match_publications.start()
        await self.update_clan_availability_embed()
        self.update_clan_availability_embed.start()
        await self.update_hosting_queue_embed()
        self.update_hosting_queue_embed.start()

        self.raid_weekend_start_notify.start()
        self.raid_weekend_auto_store.start()

        try:
            last_matching_timestamp = (await ServerState.current()).last_matching
        except (PyMongoError, ipy.errors.HTTPException, RuntimeError):
            logging.exception("Unable to read matchmaking state at startup")
            self.create_matches.start()
            return
        if last_matching_timestamp:
            last_matching = datetime.fromtimestamp(last_matching_timestamp, tz=timezone.utc)
            now = datetime.now(timezone.utc)
            # A future timestamp (clock skew) must not delay us more than one interval.
            diff = max(0, (now - last_matching).total_seconds())
            if diff < 10800:
                await asyncio.sleep(10800 - diff)

        await self.create_matches()
        self.create_matches.start()
