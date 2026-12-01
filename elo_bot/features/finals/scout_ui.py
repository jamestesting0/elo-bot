import time

import interactions as ipy

from elo_bot.config.emojis import LOADING_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.core.finals import FINAL_DISTRICTS
from elo_bot.db import Match
from elo_bot.features.finals.scouting import scout_opens_at


def scout_opening_text(opens: int | None, *, paused: bool) -> str:
    if opens is not None:
        return f"Scouting opens <t:{opens}:R>."
    if paused:
        return "Scouting opens 30 minutes before the rescheduled attack."
    return "Scouting opens 30 minutes before the scheduled match."


def scout_panel(match: Match, owner: str, attacker: int, district: int, *, manager: bool
                ) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    embed = ipy.Embed(title=f"**{FINAL_DISTRICTS[district]}**", color=embed_color(),
                      footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()))
    opens = scout_opens_at(match, attacker)
    if opens is None or time.time() < opens:
        embed.description = scout_opening_text(opens, paused=attacker in match.final_scouting_paused_sides)
    else:
        base = match.participants[1 - attacker].bases[district]
        if base and base.scout_view:
            embed.set_image(base.image)
        else:
            embed.description = f"{LOADING_EMOJI} The scout view is being prepared."

    prefix = f"finalscout|{owner}|{match.id}"
    controls = [ipy.ActionRow(ipy.StringSelectMenu(
        *(ipy.StringSelectOption(label=name, value=f"{attacker}|{index}", default=index == district)
          for index, name in enumerate(FINAL_DISTRICTS)),
        placeholder="🗺️ Select a district", custom_id=f"{prefix}|district",
    ))]
    if manager:
        controls.append(ipy.ActionRow(ipy.StringSelectMenu(
            *(ipy.StringSelectOption(label=f"Player {side + 1}'s view", value=f"{side}|{district}",
                                     description=f"Scout Player {2 - side}'s bases", default=side == attacker)
              for side in (0, 1)),
            placeholder="👁️ Select a player’s view", custom_id=f"{prefix}|view",
        )))
    last = len(FINAL_DISTRICTS) - 1
    # The district select already jumps to any district, so the page number is a label, not a jump button.
    controls.append(ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=district == 0,
                   custom_id=f"{prefix}|page|{attacker}|{max(district - 1, 0)}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY, label=f"{district + 1}/{last + 1}", disabled=True,
                   custom_id=f"{prefix}|position"),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=district == last,
                   custom_id=f"{prefix}|page|{attacker}|{min(district + 1, last)}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY, label="Forward", emoji="📨",
                   custom_id=f"{prefix}|forward|{attacker}"),
    ))
    return embed, controls


def scout_forward_text(match: Match, attacker: int, title: str) -> str | None:
    """Every district's scout image under a bold title and the thread, or None until all are ready."""
    bases = match.participants[1 - attacker].bases
    if not all(base and base.scout_view for base in bases[:len(FINAL_DISTRICTS)]):
        return None
    links = [f"[{district}]({base.image})" for district, base in zip(FINAL_DISTRICTS, bases, strict=False)]
    return "\n".join([f"**{title}** in <#{match.thread}>", *links])
