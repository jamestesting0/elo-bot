"""Visual review screens for the Final: bracket and prediction pages."""
import asyncio
from io import BytesIO

import interactions as ipy

from elo_bot.core.finals import NODE_IDS
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalPrediction
from elo_bot.discord.mentions import mention_user
from elo_bot.features.finals.bracket import automatic_pairs, build_bracket
from elo_bot.features.finals.bracket_ui import bracket_controls, bracket_embed
from elo_bot.features.finals.prediction_ui import prediction_view
from elo_bot.features.finals.rendering import render_bracket
from tests._visual import screen

PLAYERS = ("Aurora", "Basalt", "Cinder", "Drift", "Ember", "Flint", "Gale", "Harbor")
IDS = [str(1100000000000000001 + index) for index in range(len(PLAYERS))]


def _final() -> EloFinal:
    final = EloFinal.model_construct(
        season_number=13, entrant_ids=IDS, player_nicknames=dict(zip(IDS, PLAYERS)),
        seed_elo={user: 1800 - 25 * index for index, user in enumerate(IDS)})
    final.nodes = build_bracket(final, automatic_pairs(final))
    return final


def _names(final: EloFinal) -> dict[str, str]:
    return {user: mention_user(None, user, display_name=name) for user, name in final.player_nicknames.items()}


def _upload(data: bytes, name: str) -> ipy.File:
    return ipy.File(BytesIO(data), file_name=name)


def bracket_quarterfinals() -> dict:
    """`/final bracket view` while the quarterfinals are played: two decided, two in their threads."""
    final = _final()
    final.state = "ACTIVE"
    final.prediction_state = "CLOSED"
    for key in NODE_IDS[:2]:
        final.nodes[key].winner = final.nodes[key].contestants[0]
    for index, key in enumerate(NODE_IDS[2:4]):
        final.nodes[key].thread_id = str(1300000000000000001 + index)
    embed = bracket_embed(final, _names(final), submitted=42)
    controls = asyncio.run(bracket_controls(final))
    embed.set_image(url="attachment://bracket.png")
    image = render_bracket(final, None, None, final.player_nicknames)
    return screen("Final bracket", "/final bracket view", embed=embed, components=controls,
                  files=[_upload(image, "bracket.png")])


def prediction_quarterfinals() -> dict:
    """`/final predict`, first page, with two of four winners chosen."""
    final = _final()
    final.prediction_state = "OPEN"
    prediction = FinalPrediction.model_construct(
        user_id=IDS[0], season_number=13, session_revision=1, stage=0,
        draft={key: final.nodes[key].contestants[0] for key in NODE_IDS[:2]})
    embed, rows = prediction_view(final, prediction, _names(final))
    return screen("Final prediction, quarterfinals", "/final predict (ephemeral)", embed=embed, components=rows,
                  ephemeral=True)


def prediction_review() -> dict:
    """`/final predict`, review page with every pick and the rendered bracket."""
    final = _final()
    final.prediction_state = "OPEN"
    draft = {key: final.nodes[key].contestants[0] for key in NODE_IDS[:4]}
    draft |= {"SF1": draft["QF1"], "SF2": draft["QF3"], "F1": draft["QF1"]}
    prediction = FinalPrediction.model_construct(user_id=IDS[0], season_number=13, session_revision=1, stage=3,
                                                 draft=draft)
    embed, rows = prediction_view(final, prediction, _names(final))
    image = render_bracket(final, draft, None, final.player_nicknames)
    return screen("Final prediction, review", "/final predict (ephemeral)", embed=embed, components=rows,
                  ephemeral=True, files=[_upload(image, "prediction.png")])


SCREENS = {
    "final_bracket_quarterfinals": bracket_quarterfinals,
    "final_prediction_quarterfinals": prediction_quarterfinals,
    "final_prediction_review": prediction_review,
}
