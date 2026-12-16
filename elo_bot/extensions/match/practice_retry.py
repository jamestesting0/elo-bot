import logging
import re

import interactions as ipy
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from elo_bot.config.game import DISTRICT_INDEX
from elo_bot.core.finals import is_final_match
from elo_bot.db import Match
from elo_bot.discord.decorators import ignore_repeated_clicks
from elo_bot.extensions.match.groups import base
from elo_bot.features.hosting.practice_retry import (
    cancel_practice_retry,
    finish_practice_retry,
    reinvite_practice_retry,
    start_practice_retry,
    sweep_expired_practice_retries,
)
from elo_bot.features.hosting.practice_retry_ui import CANCEL_PREFIX, FINISH_PREFIX, REINVITE_PREFIX


class MatchPracticeRetryCommands:
    @base.subcommand(sub_cmd_name="retry", sub_cmd_description="Practice a Helper base from this match using a Retry Card")
    @ipy.slash_option(
        name="district",
        description="District to practice",
        opt_type=ipy.OptionType.STRING,
        required=True,
        autocomplete=True,
    )
    @ipy.max_concurrency(ipy.Buckets.USER, 1)
    async def match_retry(self, ctx: ipy.SlashContext, district: str) -> None:
        await start_practice_retry(self, ctx, district)

    @match_retry.autocomplete("district")
    async def match_retry_district_autocomplete(self, ctx: ipy.AutocompleteContext) -> None:
        typed = ctx.input_text.strip().casefold()
        match = await Match.find_one({"thread": str(ctx.channel_id)})
        if match is not None and not is_final_match(match):
            districts = [d for d in match.final_districts if d]
        else:
            districts = list(DISTRICT_INDEX)
        choices = [
            ipy.SlashCommandChoice(name=name, value=name)
            for name in districts
            if typed in name.casefold()
        ]
        await ctx.send(choices=choices[:25])

    @ipy.component_callback(re.compile(rf"^{CANCEL_PREFIX}\|[0-9a-f]{{24}}$"))
    @ignore_repeated_clicks
    async def practice_retry_cancel(self, ctx: ipy.ComponentContext) -> None:
        await cancel_practice_retry(self, ctx, PydanticObjectId(ctx.custom_id.split("|")[1]))

    @ipy.component_callback(re.compile(rf"^{FINISH_PREFIX}\|[0-9a-f]{{24}}$"))
    @ignore_repeated_clicks
    async def practice_retry_finish(self, ctx: ipy.ComponentContext) -> None:
        await finish_practice_retry(ctx, PydanticObjectId(ctx.custom_id.split("|")[1]))

    @ipy.component_callback(re.compile(rf"^{REINVITE_PREFIX}\|[0-9a-f]{{24}}$"))
    @ipy.max_concurrency(ipy.Buckets.USER, 1)
    async def practice_retry_reinvite(self, ctx: ipy.ComponentContext) -> None:
        await reinvite_practice_retry(self, ctx, PydanticObjectId(ctx.custom_id.split("|")[1]))

    @ipy.Task.create(ipy.IntervalTrigger(minutes=1))
    async def sweep_practice_retries(self) -> None:
        try:
            await sweep_expired_practice_retries(self.bot)
        except PyMongoError:
            logging.exception("Practice retry expiration sweep failed")
