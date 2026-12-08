"""The `/player settings` and `/player districts` panels: one view per player, redrawn after each change."""
from hashlib import sha256

import interactions as ipy
from interactions.models.discord.components import SelectDefaultValues

from elo_bot.config.emojis import DISTRICT_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.db import Player
from elo_bot.discord.embeds import embed_color, footer_image, profile_author
from elo_bot.features.queue.policy import AUTOQUEUE_FOREVER_EXPIRY
from elo_bot.features.queue.state import is_autoqueue_active

AUTOQUEUE_CHOICES = ("Off", "1 Day", "3 Days", "7 Days", "Forever")
# The districts each preset slot offers, as the match district select does.
DISTRICT_SLOTS = (("Barbarian Camp", "Skeleton Park", "Wizard Valley"),
                  ("Balloon Lagoon", "Builder's Workshop", "Golem Quarry"),
                  ("Dragon Cliffs", "Goblin Mines", "Capital Peak"))
# Slot -> (the district that can be unavailable, the fallbacks offered for it).
FALLBACKS = {0: ("Wizard Valley", ("Barbarian Camp", "Skeleton Park")),
             2: ("Capital Peak", ("Dragon Cliffs", "Goblin Mines"))}
NO_PRESET = "none"
_ORDINALS = ("1st", "2nd", "3rd")
# A select shows at most 25 users; the rest stay blocked and are left alone by the select.
BLOCKED_SHOWN = 25


def _panel_embed(title: str, author: ipy.User | ipy.Member, description: str) -> ipy.Embed:
    return ipy.Embed(title=title, author=profile_author(author), description=description, color=embed_color(),
                     footer=ipy.EmbedFooter(text=FOOTER_TEXT, icon_url=footer_image()))


def _autoqueue_choice(player: Player) -> str | None:
    """The select option that matches the stored autoqueue; a timed one matches none."""
    if not is_autoqueue_active(player.auto_queue):
        return "Off"
    return "Forever" if player.auto_queue == str(AUTOQUEUE_FOREVER_EXPIRY) else None


def _on_off(enabled: bool) -> str:
    return "On" if enabled else "Off"


def settings_view(player: Player, author: ipy.User | ipy.Member,
                  blocked_names: dict[str, str]) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    autoqueue = _autoqueue_choice(player)
    autoqueue_value = {"Off": "Off", "Forever": "On"}.get(autoqueue, f"On, ends <t:{player.auto_queue}:R>")
    presets = [district for district in player.district_presets if district]
    blocked = ", ".join(blocked_names.get(user, f"<@{user}>") for user in player.blocked_users) or "None"
    description = "\n".join((
        f"**Autoqueue:** {autoqueue_value}",
        f"**Challenges:** {_on_off(player.challenge)}",
        f"**Capital Peak:** {_on_off(player.capital_peak_enabled)}",
        f"**Blocked Challengers:** {blocked}",
        f"**District Presets:** {' · '.join(presets) if presets else 'Not set. Use `/player districts`.'}",
    ))
    owner = player.user_id
    autoqueue_select = ipy.StringSelectMenu(
        *(ipy.StringSelectOption(label=label, value=label, default=label == autoqueue) for label in AUTOQUEUE_CHOICES),
        placeholder="⏱️ Change autoqueue", custom_id=f"settings|autoqueue|{owner}",
    )
    shown = player.blocked_users[:BLOCKED_SHOWN]
    blocked_select = ipy.UserSelectMenu(
        placeholder="🚫 Select blocked challengers", custom_id=f"settings|blocked|{owner}|{blocked_version(player)}",
        min_values=0, max_values=BLOCKED_SHOWN,
        default_values=[SelectDefaultValues(client=None, id=int(user), type="user") for user in shown] or None,
    )
    toggles = ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                   label="Disable Challenges" if player.challenge else "Enable Challenges",
                   custom_id=f"settings|challenges|{owner}|{'off' if player.challenge else 'on'}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                   label="Disable Capital Peak" if player.capital_peak_enabled else "Enable Capital Peak",
                   custom_id=f"settings|capital_peak|{owner}|{'off' if player.capital_peak_enabled else 'on'}"),
    )
    embed = _panel_embed("**Player Settings**", author, description)
    return embed, [ipy.ActionRow(autoqueue_select), ipy.ActionRow(blocked_select), toggles]


def blocked_version(player: Player) -> str:
    """Names the users the select showed. Discord does not send a select's preselected users back, so a panel
    drawn before another change would read a removal into every user it never showed."""
    return sha256(",".join(player.blocked_users[:BLOCKED_SHOWN]).encode()).hexdigest()[:8]


def blocked_changes(stored: list[str], selected: list[str]) -> tuple[list[str], list[str]]:
    """Users to block and unblock, judged only against the users the select showed."""
    shown = stored[:BLOCKED_SHOWN]
    return ([user for user in selected if user not in shown], [user for user in shown if user not in selected])


def _preset(player: Player, slot: int, field: str = "district_presets") -> str | None:
    values = getattr(player, field)
    return values[slot] if slot < len(values) else None


def districts_view(player: Player, author: ipy.User | ipy.Member) -> tuple[ipy.Embed, list[ipy.ActionRow]]:
    lines = []
    rows = []
    has_fallback = False
    for slot, options in enumerate(DISTRICT_SLOTS):
        district = _preset(player, slot)
        fallback = _preset(player, slot, "secondary_district_presets")
        line = f"{slot + 1}. {DISTRICT_EMOJI} {district}" if district else f"{slot + 1}. Not set"
        if district and fallback and slot in FALLBACKS and district == FALLBACKS[slot][0]:
            line += f" ↪️ {fallback}"
            has_fallback = True
        lines.append(line)
        rows.append(ipy.ActionRow(ipy.StringSelectMenu(
            ipy.StringSelectOption(label="No Preset", value=NO_PRESET, default=district is None),
            *(ipy.StringSelectOption(label=name, value=name, default=name == district) for name in options),
            placeholder=f"🗺️ Select your {_ORDINALS[slot]} district", custom_id=f"districts|{slot}|{player.user_id}",
        )))
        if slot in FALLBACKS and district == FALLBACKS[slot][0]:
            source, fallback_options = FALLBACKS[slot]
            rows.append(ipy.ActionRow(ipy.StringSelectMenu(
                *(ipy.StringSelectOption(label=name, value=name, default=name == fallback)
                  for name in fallback_options),
                placeholder=f"↪️ Select a fallback for {source}",
                custom_id=f"districts|fallback{slot}|{player.user_id}",
            )))
    notes = "*Presets are picked for you in new matches.*"
    if has_fallback:
        notes += "\n*↪️ is used when the district before it is unavailable.*"
    return _panel_embed("**District Presets**", author, "\n".join(lines) + "\n\n" + notes), rows


def district_changes(player: Player, slot: int, value: str) -> dict[str, str | None] | None:
    """The `$set` for choosing `value` in a slot, or None when the slot does not offer it."""
    district = None if value == NO_PRESET else value
    if district is not None and district not in DISTRICT_SLOTS[slot]:
        return None
    changes = {f"district_presets.{slot}": district}
    # A fallback belongs to the district it replaces; choosing another district drops it.
    if district != _preset(player, slot):
        changes[f"secondary_district_presets.{slot}"] = None
    return changes


def fallback_changes(player: Player, slot: int, value: str) -> dict[str, str] | None:
    """The `$set` for a fallback, or None when the slot's district no longer takes one or does not offer it."""
    source, options = FALLBACKS.get(slot, (None, ()))
    if _preset(player, slot) != source or value not in options:
        return None
    return {f"secondary_district_presets.{slot}": value}
