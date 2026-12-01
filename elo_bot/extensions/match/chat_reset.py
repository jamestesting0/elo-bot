import re

import interactions as ipy
from beanie import PydanticObjectId

from elo_bot.config.game import HOST_CLAN_CHOICES
from elo_bot.config.ids import LVL2_ROLES
from elo_bot.extensions.match.groups import helper_group
from elo_bot.features.hosting.chat_reset import CANCEL_PREFIX, cancel_chat_reset, start_chat_reset


class MatchChatResetCommands:
    @helper_group.subcommand(sub_cmd_name="reset-chat",
                             sub_cmd_description="Have Helper send 1 to 100 in a host clan's chat")
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    @ipy.slash_option(name="clan", description="The host clan whose chat to reset", opt_type=ipy.OptionType.STRING,
                      required=True, choices=HOST_CLAN_CHOICES)
    async def match_helper_reset_chat(self, ctx: ipy.SlashContext, clan: str) -> None:
        await start_chat_reset(self, ctx, clan)

    @ipy.component_callback(re.compile(rf"^{CANCEL_PREFIX}\|[0-9a-f]{{24}}$"))
    @ipy.check(ipy.has_any_role(*LVL2_ROLES))
    async def clan_chat_reset_cancel(self, ctx: ipy.ComponentContext) -> None:
        await cancel_chat_reset(self, ctx, PydanticObjectId(ctx.custom_id.split("|")[1]))
