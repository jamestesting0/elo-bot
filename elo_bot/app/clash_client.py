import coc

from elo_bot.db import Player


class PlayerNameCachingClient(coc.EventsClient):
    async def get_player(self, player_tag, *args, **kwargs):
        account = await super().get_player(player_tag, *args, **kwargs)
        await Player.get_pymongo_collection().update_one(
            {"tag": account.tag}, {"$set": {"last_known_name": account.name}}
        )
        return account
