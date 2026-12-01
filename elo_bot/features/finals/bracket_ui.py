import interactions as ipy

from elo_bot.config.presentation import CLAN_LINK_PREFIX, FOOTER_TEXT, GREEN_COLOR
from elo_bot.discord.embeds import footer_image
from elo_bot.core.finals import NODE_IDS, ROUND_NODES, round_of
from elo_bot.core.parsing import get_destruction, get_stars
from elo_bot.db import Clan, EloFinal, EloFinalMatch, Match
from elo_bot.db.final_models import FinalMatchResult
from elo_bot.discord.mentions import fetch_members, mention_user
from elo_bot.features.finals.bracket import seeded_players
from elo_bot.features.finals.embeds import final_embed
from elo_bot.features.finals.head_to_head import final_matchup_attachment
from elo_bot.features.finals.labels import (
    NO_ACTIVITY, PairingActivity, final_player_link, match_line, match_mode, matchup, prediction_label,
)
from elo_bot.features.matches.announcements import host_value
from elo_bot.features.matches.messages import with_watch_button
from elo_bot.features.hosting.start_ui import spectate_button


def bracket_embed(final: EloFinal, names: dict[str, str] | None = None, submitted: int = 0,
                  activity: PairingActivity = NO_ACTIVITY) -> ipy.Embed:
    names = names or {}
    embed = final_embed(final.season_number, "Bracket" if final.nodes else "Entrants")
    if not final.nodes:
        embed.description = (f"{len(final.entrant_ids)} of 8 entrants\nThe bracket hasn't been created yet.\n\n"
                             + "\n".join(f"{index}. {names.get(user, mention_user(None, user))}"
                                         for index, user in enumerate(seeded_players(final), 1)))
    else:
        cancelled = final.state in {"CANCELLING", "CANCELLED"}
        if cancelled:
            embed.description = "**Cancelled.**"
        elif final.champion:
            embed.description = f"**Champion:** {names.get(final.champion, mention_user(None, final.champion))}"
        for round_name, ids in ROUND_NODES.items():
            lines = [match_line(final.nodes[key], names, activity, cancelled=cancelled)
                     for key in ids if key in final.nodes]
            while lines:
                value = lines.pop(0)
                while lines and len(value) + len(lines[0]) + 1 <= 1024:
                    value += "\n" + lines.pop(0)
                embed.add_field(name=f"**{round_name}**", value=value, inline=False)
        if final.predictions_ever_opened:
            embed.add_field(name="**Predictions**",
                            value=f"{prediction_label(final.prediction_state)} · {submitted:,} submitted", inline=False)
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    return embed


def match_option_label(final: EloFinal, node: EloFinalMatch) -> str:
    players = [final.player_nicknames.get(user, user) + (" (Winner)" if user == node.winner else "")
               for user in node.contestants]
    return f"{node.id} · {' vs. '.join(players)}"[:100]


def match_option_description(node: EloFinalMatch, result: FinalMatchResult | None,
                             activity: PairingActivity) -> str:
    if node.winner:
        if result is None:
            return "Ended"
        if result.snapshot.outcome == "Forfeit":
            return "Forfeit"
        totals = [f"{sum(get_stars(score) for score in result.snapshot.scores[user])}⭐ "
                  f"{sum(get_destruction(score) for score in result.snapshot.scores[user])}%"
                  for user in result.snapshot.contestants]
        return "Ended · " + " — ".join(totals)
    if node.id in activity.war:
        return "War-style"
    if node.id in activity.live:
        return "Live now"
    if node.state == "NEEDS_MANAGER":
        return "Awaiting a manager decision"
    return "Scheduled" if any(node.scheduled_times) else "Not scheduled"


async def bracket_controls(final: EloFinal, activity: PairingActivity = NO_ACTIVITY) -> list[ipy.ActionRow]:
    controls = []
    # A pairing is listed once its round started; a cancelled Final keeps only its results.
    playing = final.state not in {"CANCELLING", "CANCELLED"}
    nodes = [node for key in NODE_IDS if (node := final.nodes.get(key)) and not node.bye and all(node.contestants)
             and ((node.result_id and node.winner) or (playing and node.thread_id))]
    # The newest round comes first; a round keeps its bracket order (sorted() is stable).
    rounds = list(ROUND_NODES)
    nodes = sorted(nodes, key=lambda node: -rounds.index(round_of(node.id)))
    if nodes:
        result_ids = [node.result_id for node in nodes if node.result_id and node.winner]
        results = ({result.id: result
                    for result in await FinalMatchResult.find({"_id": {"$in": result_ids}}).to_list()}
                   if result_ids else {})
        options = [ipy.StringSelectOption(label=match_option_label(final, node), value=node.id,
                                          description=match_option_description(node, results.get(node.result_id),
                                                                               activity))
                   for node in nodes]
        controls.append(ipy.ActionRow(ipy.StringSelectMenu(*options, custom_id=f"finalmatch|{final.id}",
                                                          placeholder="🔍 View a match")))
    # Buttons go below the select menu.
    if final.active and final.prediction_state == "OPEN":
        controls.append(ipy.ActionRow(ipy.Button(label="Predict", emoji="🔮", style=ipy.ButtonStyle.PRIMARY,
                                                 custom_id=f"finalpredict|{final.id}")))
    return controls


def _time_field(timestamp: int) -> str:
    return (f"{ipy.Timestamp.fromtimestamp(timestamp).format(ipy.TimestampStyles.LongDateTime)}\n"
            f"{ipy.Timestamp.fromtimestamp(timestamp).format(ipy.TimestampStyles.RelativeTime)}")


async def match_view(final: EloFinal, node: EloFinalMatch,
                     guild: ipy.Guild) -> tuple[ipy.Embed, list[ipy.ActionRow], ipy.File | None]:
    """The private card for an undecided pairing: Spectate while live, the matchup graphic before it starts.

    The caller sends and then closes the returned file.
    """
    source = await Match.get(node.match_id) if node.match_id else None
    mode = "war" if node.scheduled_is_war else (match_mode(source) if source is not None else None)
    members = await fetch_members(guild, node.contestants)
    names = {user: final_player_link(final, user, member) for user, member in members.items()}
    times = [time for time in node.scheduled_times if time is not None]
    title, description, fields, controls = f"{node.id} · Match", None, [], []
    if mode == "live":
        host, tag = source.hosts[0], source.host_clans[0]
        clan = await Clan.find_one({"tag": tag})
        title = f"{node.id} · Match Started"
        fields = [("**Host**", host_value((await fetch_members(guild, [host])).get(host) if host else None, host)),
                  ("**Time**", _time_field(source.times[0])),
                  ("**Host Clan**", f"[{clan.name if clan else tag}]({CLAN_LINK_PREFIX}{tag.lstrip('#')})")]
        fields = [(name, value) for name, value in fields if value is not None]
        controls = [ipy.ActionRow(spectate_button(f"live_spectate|{source.token}|{source.times[0]}"))]
    elif mode == "war":
        description = "War-style match. No spectating."
    elif node.state == "NEEDS_MANAGER":
        description = "Awaiting a manager decision."
    elif times:
        title = f"{node.id} · Match Scheduled"
        fields = [("**Time**", _time_field(times[0]))]
    else:
        description = "Not scheduled yet." if node.thread_id else "Not started yet."
    embed = final_embed(final.season_number, title, description=description)
    if mode == "live":
        embed.color = GREEN_COLOR
    embed.add_field(name="**Players**", value=matchup(node.contestants, None, names))
    for name, value in fields:
        embed.add_field(name=name, value=value)
    matchup_file = None
    if node.first_actual_started_at is None:
        # Before either side starts, show the same matchup artwork as the betting board.
        matchup_file = await final_matchup_attachment(final, tuple(node.contestants), members)
        if matchup_file is not None:
            embed.set_image(url=f"attachment://{matchup_file.file_name}")
    embed.set_footer(text=FOOTER_TEXT, icon_url=footer_image())
    if source is not None and source.stream_url:
        controls = with_watch_button(controls, source.stream_url)
    return embed, controls, matchup_file
