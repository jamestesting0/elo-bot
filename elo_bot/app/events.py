import coc
import interactions as ipy

from elo_bot.app.error_reports import report_unexpected_error
from elo_bot.discord import runtime
from elo_bot.config.ids import RAID_CHANNEL
from elo_bot.features.base_store.slots import clear_all_base_store_slots
from elo_bot.features.raid import raid_post_interaction


@ipy.listen(ipy.events.Startup)
async def on_start():
    print('Logged in as')
    print(runtime.bot.user.username)
    print(runtime.bot.user.id)
    print(ipy.__version__)
    print(coc.__version__)
    print('------')


@coc.ClientEvents.raid_weekend_end()
async def on_raid_weekend_end():
    bot = runtime.bot
    try:
        await clear_all_base_store_slots(bot=bot)
    except Exception as error:
        await report_unexpected_error(error)

    try:
        channel = await bot.fetch_channel(RAID_CHANNEL)
        if channel is None:
            return
        messages = await channel.fetch_messages()
    except ipy.errors.HTTPException as error:
        await report_unexpected_error(error)
        return

    for message in messages:
        if raid_post_interaction(message, bot.user.id) is None:
            continue
        try:
            await message.delete()
        except ipy.errors.NotFound:
            continue
        except ipy.errors.HTTPException as error:
            await report_unexpected_error(error)
