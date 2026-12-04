"""The `/data edit match` card. Select options carry the values their modals prefill, so opening one reads nothing."""

import re

import interactions as ipy

from elo_bot.config.emojis import CROSS_EMOJI, LOSS_EMOJI, TICK_EMOJI, WIN_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.db import MatchPlayerStats
from elo_bot.db.match_edit_models import MatchEditDraft
from elo_bot.db.result_models import ResultRecordSnapshot
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.mentions import mention_user
from elo_bot.discord.modals import ModalSelectLabel

UNKNOWN_PLAYER = "Unknown Player"
SCORE_PLACEHOLDER = "Format: [stars].[destruction]"
DELETE_PROMPT = "Delete this match? Both players' Elo changes are reversed."


def _bold(name: str) -> str:
    return "**" + re.sub(r"([\\`*_~\[\]<>|])", r"\\\1", name) + "**"


def _score(stats) -> str:
    return f"{stats.stars}⭐ {stats.destruction}%"


def _result(stats: MatchPlayerStats) -> str:
    return f"{WIN_EMOJI if stats.won else LOSS_EMOJI} `{stats.elo_change:+d}`"


def _time(ts: int, style: ipy.TimestampStyles) -> str:
    return ipy.Timestamp.fromtimestamp(ts).format(style)


def _kind(record: ResultRecordSnapshot) -> str:
    return "Challenge" if record.is_challenge else "Ranked"


def _changes(draft: MatchEditDraft) -> list[str]:
    original, edited = draft.original, draft.edited

    def name(user: str) -> str:
        return _bold(draft.names.get(user, UNKNOWN_PLAYER))

    lines = []
    for user, stats in edited.players.items():
        for district, score in stats.districts.items():
            old = original.players[user].districts[district]
            if (old.stars, old.destruction) != (score.stars, score.destruction):
                lines.append(f"{name(user)} · {district} `{_score(old)}` → `{_score(score)}`")
    for user, stats in edited.players.items():
        old = original.players[user]
        if (old.won, old.elo_change) != (stats.won, stats.elo_change):
            line = f"{name(user)} {_result(old)} → {_result(stats)}"
            if user in draft.elos and old.elo_change != stats.elo_change:
                line += f" · Elo `{draft.elos[user]}` → `{draft.elos[user] + stats.elo_change - old.elo_change}`"
            lines.append(line)
    if original.time != edited.time:
        lines.append(f"**Time** {_time(original.time, ipy.TimestampStyles.ShortDateTime)} → "
                     f"{_time(edited.time, ipy.TimestampStyles.ShortDateTime)}")
    if original.is_challenge != edited.is_challenge:
        lines.append(f"**Type** {_kind(original)} → {_kind(edited)}")
    return lines


def match_edit_embed(draft: MatchEditDraft) -> ipy.Embed:
    record = draft.edited
    first, second = record.players.values()
    names = " vs. ".join(f"{mention_user(None, user, display_name=draft.names.get(user, UNKNOWN_PLAYER))} "
                         f"{_result(stats)}" for user, stats in record.players.items())
    embed = ipy.Embed(
        title=f"**Edit {_kind(record)} Match · {record.id}**",
        description=f"{names}\n{_time(record.time, ipy.TimestampStyles.LongDateTime)}\n"
                    f"{_time(record.time, ipy.TimestampStyles.RelativeTime)}",
        color=embed_color(),
    )
    if scores := [f"**{district}** · `{_score(score)}` — `{_score(second.districts[district])}`"
                  for district, score in first.districts.items() if district in second.districts]:
        embed.add_field(name="**Scores**", value="\n".join(scores))
    embed.add_field(name="**Total**", value=f"`{_score(first)}` — `{_score(second)}`")
    if changes := _changes(draft):
        embed.add_field(name="**Changes**", value="\n".join(changes))
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    return embed


def match_edit_components(draft: MatchEditDraft) -> list[ipy.ActionRow]:
    record = draft.edited
    names = [draft.names.get(user, UNKNOWN_PLAYER) for user in record.players]
    rows = []
    scores = [
        ipy.StringSelectOption(label=f"{names[side]} · {district}"[:100], description=f"{score.stars}★ {score.destruction}%",
                               value=f"score|{side}|{index}|{score.stars}.{score.destruction}")
        for side, stats in enumerate(record.players.values())
        for index, (district, score) in enumerate(stats.districts.items())
    ]
    if scores:
        rows.append(ipy.ActionRow(ipy.StringSelectMenu(*scores, placeholder="✏️ Edit a score",
                                                       custom_id=f"match_edit_score|{draft.id}")))
    details = [
        *(ipy.StringSelectOption(label=f"{names[side]} · Elo Change"[:100], value=f"elo|{side}|{stats.elo_change:+d}")
          for side, stats in enumerate(record.players.values())),
        ipy.StringSelectOption(label="Match Time", value=f"time|{record.time}"),
        ipy.StringSelectOption(label="Match Type", value=f"type|{_kind(record).lower()}"),
    ]
    rows.append(ipy.ActionRow(ipy.StringSelectMenu(*details, placeholder="⚙️ Edit the match details",
                                                   custom_id=f"match_edit_detail|{draft.id}")))
    save = ipy.Button(label="Save", emoji=TICK_EMOJI, style=ipy.ButtonStyle.SUCCESS,
                      custom_id=f"match_edit_save|{draft.id}", disabled=draft.edited == draft.original)
    if draft.edited != draft.original:
        rows.append(ipy.ActionRow(save, ipy.Button(label="Discard", emoji=CROSS_EMOJI, style=ipy.ButtonStyle.DANGER,
                                                   custom_id=f"match_edit_discard|{draft.id}")))
    else:
        rows.append(ipy.ActionRow(
            save,
            ipy.Button(label="Delete", emoji=CROSS_EMOJI, style=ipy.ButtonStyle.DANGER,
                       custom_id=f"match_edit_delete|{draft.id}|{draft.revision}"),
            ipy.Button(label="Export", emoji="📄", style=ipy.ButtonStyle.SECONDARY,
                       custom_id=f"match_edit_export|{draft.id}"),
        ))
    return rows


def match_edit_message(draft: MatchEditDraft, content: str = "") -> dict:
    return {"content": content, "embeds": [match_edit_embed(draft)], "components": match_edit_components(draft)}


def delete_prompt_components(draft_id: str, revision: str) -> list[ipy.ActionRow]:
    return [ipy.ActionRow(
        ipy.Button(label="Cancel", emoji=CROSS_EMOJI, style=ipy.ButtonStyle.DANGER,
                   custom_id=f"match_edit_delete_cancel|{draft_id}"),
        ipy.Button(label="Confirm", emoji=TICK_EMOJI, style=ipy.ButtonStyle.SUCCESS,
                   custom_id=f"match_edit_delete_confirm|{draft_id}|{revision}"),
    )]


def score_modal(draft_id: str, side: str, index: str, title: str, score: str) -> ipy.Modal:
    return ipy.Modal(
        ipy.ShortText(label="Score", custom_id="score", value=score, max_length=7, placeholder=SCORE_PLACEHOLDER),
        title=title[:45], custom_id=f"match_edit_score_modal|{draft_id}|{side}|{index}",
    )


def elo_change_modal(draft_id: str, side: str, title: str, elo_change: str) -> ipy.Modal:
    return ipy.Modal(
        ipy.ShortText(label="Elo Change", custom_id="elo_change", value=elo_change, max_length=5,
                      placeholder="e.g. +15 or -15"),
        title=title[:45], custom_id=f"match_edit_elo_modal|{draft_id}|{side}",
    )


def time_modal(draft_id: str, time: str) -> ipy.Modal:
    return ipy.Modal(
        ipy.ShortText(label="Unix Time", custom_id="time", value=time, max_length=40,
                      placeholder="e.g. 1764710040 or <t:1764710040:F>"),
        title="Edit Match Time", custom_id=f"match_edit_time_modal|{draft_id}",
    )


def type_modal(draft_id: str, kind: str) -> ipy.Modal:
    return ipy.Modal(
        ModalSelectLabel(label="Match Type", component=ipy.StringSelectMenu(
            ipy.StringSelectOption(label="Ranked", value="ranked", default=kind == "ranked"),
            ipy.StringSelectOption(label="Challenge", value="challenge", default=kind == "challenge"),
            custom_id="match_type",
        )),
        title="Edit Match Type", custom_id=f"match_edit_type_modal|{draft_id}",
    )
