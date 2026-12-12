from datetime import UTC, datetime
import logging
import re

import anyio
import interactions as ipy

from elo_bot.config.emojis import application_emoji, render_emoji_markup
from elo_bot.config.presentation import BANNER_IMAGE, FOOTER_TEXT
from elo_bot.discord.embeds import embed_color, footer_image
from elo_bot.discord.files import memory_file
from elo_bot.core.finals import FinalError
from elo_bot.core.season_calendar import SeasonCalendar
from elo_bot.features.embeds.elo_kings import elo_king_avatars, elo_king_rows
from elo_bot.features.finals.rendering import render_elo_kings
from elo_bot.features.seasons.ongoing import ongoing_season_calendar

STATIC_EMBED_TYPES = ("Elo Information", "Elo Final")
INFORMATION_TITLE = "**Clan Capital Elo System**"


async def send_static_embed(channel, embed_type: str, bot: ipy.Client) -> ipy.Message:
    match embed_type:
        case "Elo Information":
            embed, controls, file = await elo_information(bot)
        case "Elo Final":
            embed, controls = elo_final()
            file = None
        case _:
            raise ValueError(f"Unknown static embed: {embed_type}")
    return await channel.send(embed=embed, components=controls, file=file)


def information_description(text: str, calendar: SeasonCalendar) -> str:
    missing = []
    for label, moment in (("Elo Final", calendar.final_selection), ("Season End", calendar.season_ends)):
        stamp = int(moment.timestamp())
        line = f"**{label}** · <t:{stamp}:D> · <t:{stamp}:R>"
        text, count = re.subn(rf"^\*\*{label}\*\* · <t:\d+:D> · <t:\d+:R>$", line, text, count=1, flags=re.MULTILINE)
        if not count:
            missing.append(line)
    if missing and "{season_dates}" not in text:
        text = "{season_dates}\n\n" + text
    return text.replace("{season_dates}", "\n".join(missing))


async def elo_information(bot: ipy.Client) -> tuple[ipy.Embed, list[ipy.ActionRow], ipy.File | None]:
    calendar = await ongoing_season_calendar(datetime.now(UTC))
    with open("assets/embeds/information.md", encoding="utf-8") as source:
        information = source.read()
    description = information_description(render_emoji_markup(information), calendar)
    embed = ipy.Embed(
        title=INFORMATION_TITLE,
        description=description,
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        images=[ipy.EmbedAttachment(url=BANNER_IMAGE)],
        color=embed_color(),
    )
    file = None
    rows = await elo_king_rows(information)
    if rows:
        avatars = await elo_king_avatars(bot, rows)
        portraits = [(row.label, row.highest_elo, avatars.get(row.user_id)) for row in rows]
        try:
            rendered = await anyio.to_thread.run_sync(render_elo_kings, portraits)
        except (OSError, FinalError):
            logging.exception("Could not render the Elo Kings leaderboard")
        else:
            file = memory_file(rendered, "elo-kings.png")
            embed.set_image(url="attachment://elo-kings.png")

    participate_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="Participate",
        custom_id="participate_button",
        emoji=application_emoji("war")
    )

    build_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="Base Building",
        custom_id="build_button",
        emoji=application_emoji("grandbuilder")
    )

    rewards_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="Rewards",
        custom_id="rewards_button",
        emoji=application_emoji("goldpass")
    )

    support_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="Support",
        custom_id="support_button",
        emoji="🛠️"
    )

    readme_button = ipy.Button(
        style=ipy.ButtonStyle.GRAY,
        label="README",
        custom_id="readme_button",
        emoji="📖"
    )

    video_button = ipy.Button(
        style=ipy.ButtonStyle.URL,
        label="Youtube",
        url="https://www.youtube.com/watch?v=1bUDs5g-YOE&list=PLCBSjHpUFbfGiwqK-xf1R5FdGqrFBf3rk&pp=gAQB",
        emoji=application_emoji("youtube")
    )
    return embed, [
        ipy.ActionRow(participate_button, support_button),
        ipy.ActionRow(rewards_button, build_button),
        ipy.ActionRow(readme_button, video_button),
    ], file


def elo_final() -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    embed = ipy.Embed(
        title="**Elo Final**",
        description="At the end of every season, the top Elo players meet in a knockout bracket for the "
                    "Elo Kings title. Predict the bracket and bet tokens on each match.",
        footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()),
        color=embed_color(),
    )
    details_button = ipy.Button(style=ipy.ButtonStyle.GRAY, label="Details", emoji="📅",
                                custom_id="elo_final_details")
    notify_button = ipy.Button(style=ipy.ButtonStyle.GRAY, label="Get Notified", emoji="🔔",
                               custom_id="elo_final_notify")
    return embed, [ipy.ActionRow(details_button, notify_button)]
