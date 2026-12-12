"""Visual review screens for the Final: bracket and prediction pages."""
import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.core.finals import NODE_IDS
from elo_bot.db import EloFinal
from elo_bot.db.final_models import FinalPrediction
from elo_bot.db.match_models import FinalScoutReminder
from elo_bot.discord.mentions import mention_user
from elo_bot.extensions.match.bases import MatchBaseCommands
from elo_bot.features.finals.bracket import automatic_pairs, build_bracket
from elo_bot.features.finals.bracket_ui import bracket_controls, bracket_embed
from elo_bot.features.finals.prediction_ui import prediction_view
from elo_bot.features.finals import scouting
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


def scout_reminder() -> dict:
    """The reminder posted in a Final match thread when scouting opens, 30 minutes before the match."""
    players = IDS[:2]
    match = SimpleNamespace(
        id=1, thread=1300000000000000001, is_war=False, final_id="f", final_node_id="QF1",
        final_contestant_revision=1, final_attempt=1, scheduled_times=[0], times=[0], final_scout_reminders={},
        participants=[SimpleNamespace(user_id=user) for user in players])
    bot = MagicMock()
    bot.mention_command.return_value = "</match base scout:1400000000000000001>"
    thread = MagicMock(send=AsyncMock(return_value=SimpleNamespace(id=1500000000000000001)))
    collection = MagicMock(update_one=AsyncMock(return_value=SimpleNamespace(matched_count=1)))
    # Only the database claim is faked; the message is whatever _deliver_reminder sends.
    claimed = SimpleNamespace(final_scout_reminders={"n": FinalScoutReminder(claimed_at=1796600000.0)})
    with (patch.object(scouting.time, "time", return_value=1796600000.0),
          patch.object(scouting.Match, "get_pymongo_collection", return_value=collection),
          patch.object(scouting, "_due_reminders", return_value={"n": 0}),
          patch.object(scouting, "_current_reminder_match", AsyncMock(return_value=claimed))):
        asyncio.run(scouting._deliver_reminder(thread, bot, match, "n"))
    return screen("Final scout reminder", "Final match thread, when scouting opens", call=thread.send.await_args,
                  names={user: PLAYERS[index] for index, user in enumerate(players)})


def _scout_forward(outcome: str) -> dict:
    async def run():
        bases = [SimpleNamespace(image=f"https://example.test/{index}.webp", scout_view=True) for index in range(7)]
        match = SimpleNamespace(
            thread="1300000000000000001", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id=IDS[0]), SimpleNamespace(user_id=IDS[1], bases=bases)])
        ctx = MagicMock()
        ctx.custom_id = f"finalscout|{IDS[0]}|0123456789abcdef01234567|forward|0"
        ctx.author.id = int(IDS[0])
        ctx.channel.id = int(match.thread)
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        dm = {}

        async def download(url, filename):
            if outcome == "download":
                return False
            if outcome == "oversized":
                with open(filename, "wb") as file:
                    file.truncate(20 * 1024 * 1024 + 1)
                return True
            Path(filename).write_bytes(Path("assets/images/unavailable.png").read_bytes())
            return True

        async def send(*args, **kwargs):
            if outcome == "forbidden":
                raise ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden"))
            if outcome == "upload":
                raise ipy.errors.HTTPException(MagicMock(status=500, reason="Server Error"))
            if outcome == "rejected_size":
                raise ipy.errors.HTTPException(MagicMock(status=413, reason="Too large"))
            uploads = [ipy.File(BytesIO(Path(file.file).read_bytes()), file_name=file.file_name)
                       for file in kwargs.get("files", [])]
            dm["screen"] = screen("Scout images", "Final scout Forward DM", content=args[0], files=uploads,
                                  embeds=kwargs.get("embeds", []))

        ctx.author.send = AsyncMock(side_effect=send)
        cog = SimpleNamespace(_scout_attackers=lambda _ctx, _match: (0,))
        with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
              patch("elo_bot.extensions.match.bases.EloFinal.get",
                    AsyncMock(return_value=SimpleNamespace(player_nicknames=dict(zip(IDS, PLAYERS))))),
              patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
              patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
              patch("elo_bot.extensions.match.bases.download_file", side_effect=download)):
            callback = MatchBaseCommands.final_scout_forward.callback
            await getattr(callback, "func", callback)(cog, ctx)
        if outcome == "success":
            return dm["screen"]
        title = {"forbidden": "DM unavailable", "download": "Download failed", "upload": "Upload failed",
                 "oversized": "Image too large", "rejected_size": "Upload too large"}[outcome]
        return screen(title,
                      "Final scout Forward (ephemeral)", call=ctx.send.await_args)

    return asyncio.run(run())


SCREENS = {
    "final_bracket_quarterfinals": bracket_quarterfinals,
    "final_prediction_quarterfinals": prediction_quarterfinals,
    "final_prediction_review": prediction_review,
    "final_scout_reminder": scout_reminder,
    "final_scout_forward_dm": lambda: _scout_forward("success"),
    "final_scout_forward_forbidden": lambda: _scout_forward("forbidden"),
    "final_scout_forward_download_failed": lambda: _scout_forward("download"),
    "final_scout_forward_upload_failed": lambda: _scout_forward("upload"),
    "final_scout_forward_oversized": lambda: _scout_forward("oversized"),
    "final_scout_forward_rejected_size": lambda: _scout_forward("rejected_size"),
}
