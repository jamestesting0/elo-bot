"""Visual review screens for match threads."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import interactions as ipy

from elo_bot.config.game import HOST_CLAN_OPTIONS
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.db import BaseLink, Match, Participant
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.mentions import mention_user
from elo_bot.features.hosting.start_ui import start_components
from elo_bot.features.hosting.war.helper_spectate import spectate_results_required
from elo_bot.features.matches.base_assignment import BaseAssignment, assignment_receipt
from elo_bot.features.matches.messages import mark_match_message_ended
from tests._visual import screen

PLAYER_ID, OPPONENT_ID, HOST_ID = "1100000000000000001", "1100000000000000002", "1100000000000000009"
STARTED_AT = 1796641200  # 2026-12-07 11:00 UTC, an hour before the catalog's clock


def war_side_ended() -> dict:
    """A war side's thread message once its three results are stored: corrections and Spectate stay."""
    clan = HOST_CLAN_OPTIONS[0]
    match = Match.model_construct(
        token="VISUAL", is_war=True, times=[STARTED_AT, None], hosts=[HOST_ID, None], host_clans=[clan.value, None],
        participants=[Participant(user_id=PLAYER_ID, result=["3.100"] * 3), Participant(user_id=OPPONENT_ID)])
    started = ipy.Embed(
        title="**Match Started**",
        fields=[
            ipy.EmbedField(name="**Time**", value=f"<t:{STARTED_AT}:F>\n<t:{STARTED_AT}:R>"),
            ipy.EmbedField(name="**Host**", value=mention_user(None, HOST_ID, display_name="Host")),
            ipy.EmbedField(name="**Host Clan**", value=f"[{clan.label}]("
                           f"https://link.clashofclans.com/en?action=OpenClanProfile&tag=%23{clan.value[1:]})"),
        ],
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color(),
    )
    message = SimpleNamespace(id=43, _channel_id=42, embeds=[started], edit=AsyncMock(),
                              components=start_components(match, 0, show_clan_select=True))
    asyncio.run(mark_match_message_ended(message))
    # An edit that leaves out components keeps the message's current ones, as Discord does.
    shown = {"content": f"<@{PLAYER_ID}>", "components": message.components, **message.edit.await_args.kwargs}
    return screen("War side ended", "match thread, after Store Result", names={PLAYER_ID: "Aurora", HOST_ID: "Host"},
                  **shown)


def assigned_bases(state: str) -> dict:
    base = BaseLink(link="https://example.test/hidden", image="image")
    match = Match.model_construct(
        id="000000000000000000000001", token="VISUAL", hosts=[HOST_ID, HOST_ID],
        final_districts=["Barbarian Camp", "Golem Quarry", "Dragon Cliffs"],
        participants=[Participant(user_id=PLAYER_ID, bases=[base] * 3),
                      Participant(user_id=OPPONENT_ID, bases=[base, base, None if state == "partial" else base])])
    before = {0: (False, True, False)}
    if state == "both":
        before[1] = (False, False, False)
    if state == "existing":
        before[0] = (True, True, True)
    receipt = assignment_receipt(BaseAssignment(match, before), {0: "James", 1: "Aurora"}, HOST_ID, HOST_ID)
    return screen(f"Helper assignment · {state}", "/match base assign", **receipt)


SCREENS = {"match_war_side_ended": war_side_ended,
           "match_spectate_blocked": lambda: screen(
               "Spectate unavailable", "Spectate · results not stored", ephemeral=True,
               content=spectate_results_required(OPPONENT_ID, "1100000000000000042"),
               names={OPPONENT_ID: "Aurora", "1100000000000000042": "match-42"}),
           **{f"match_assign_{state}": lambda state=state: assigned_bases(state)
              for state in ("complete", "partial", "existing", "both")}}
