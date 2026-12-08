"""The `/player settings` and `/player districts` panels: one view per player, redrawn after each change."""
from hashlib import sha256

import interactions as ipy
from interactions.models.discord.components import SelectDefaultValues

from elo_bot.config.emojis import DISTRICT_EMOJI
from elo_bot.config.presentation import FOOTER_TEXT
from elo_bot.db import Player
from elo_bot.discord.embeds import embed_color, footer_image, profile_author, v2_footer_text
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
BLOCKED_PER_PAGE = 10
# A user select takes at most 25 users: this page's, plus any new ones picked with them.
BLOCKED_SELECT_MAX = 25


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


def blocked_page(player: Player, page: int) -> tuple[int, int, list[str]]:
    """The clamped page, the page count, and the blocked users on that page in stored order."""
    pages = max(1, -(-len(player.blocked_users) // BLOCKED_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    return page, pages, player.blocked_users[page * BLOCKED_PER_PAGE:(page + 1) * BLOCKED_PER_PAGE]


def blocked_version(page: int, shown: list[str]) -> str:
    """Names the page and the users its select preselected. Discord does not send a select's preselected users
    back, so a panel drawn before another change would read a removal into every user it no longer shows."""
    return sha256(f"{page}:{','.join(shown)}".encode()).hexdigest()[:8]


def blocked_changes(shown: list[str], selected: list[str]) -> tuple[list[str], list[str]]:
    """Users to block and unblock, judged only against the users this page's select showed."""
    return [user for user in selected if user not in shown], [user for user in shown if user not in selected]


def _blocked_pager(owner: str, page: int, pages: int) -> ipy.ActionRow:
    return ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="◀️️", disabled=page == 0,
                   custom_id=f"settings|blockedpage|{owner}|{max(0, page - 1)}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY, label=f"{page + 1}/{pages}", disabled=True,
                   custom_id="settings_blocked_page_number"),
        ipy.Button(style=ipy.ButtonStyle.PRIMARY, label="▶️", disabled=page == pages - 1,
                   custom_id=f"settings|blockedpage|{owner}|{min(pages - 1, page + 1)}"),
    )


def settings_view(player: Player, page: int, names: dict[str, str],
                  resolved: set[str]) -> list[ipy.ContainerComponent | ipy.ActionRow]:
    """The whole panel: the card (text, the Blocked Challengers pager, the footer), then its controls below it.

    `names` are the page's blocked users as links; `resolved` are those Discord can show in the select.
    An ID Discord cannot show stays blocked: it is listed, but never preselected, so it is never unblocked."""
    page, pages, users = blocked_page(player, page)
    shown = [user for user in users if user in resolved]
    autoqueue = _autoqueue_choice(player)
    autoqueue_value = {"Off": "Off", "Forever": "On"}.get(autoqueue, f"On, ends <t:{player.auto_queue}:R>")
    presets = [district for district in player.district_presets if district]
    header = "\n".join((
        "**Player Settings**",
        f"**Autoqueue:** {autoqueue_value}",
        f"**Challenges:** {_on_off(player.challenge)}",
        f"**Capital Peak:** {_on_off(player.capital_peak_enabled)}",
        f"**District Presets:** {' · '.join(presets) if presets else 'Not set. Use `/player districts`.'}",
    ))
    blocked = "\n".join(names.get(user, f"<@{user}>") for user in users) or "None"
    owner = player.user_id
    contents: list[ipy.TextDisplayComponent | ipy.ActionRow] = [
        ipy.TextDisplayComponent(header),
        ipy.TextDisplayComponent(f"**Blocked Challengers**\n{blocked}"),
    ]
    if pages > 1:
        contents.append(_blocked_pager(owner, page, pages))
    autoqueue_select = ipy.StringSelectMenu(
        *(ipy.StringSelectOption(label=label, value=label, default=label == autoqueue) for label in AUTOQUEUE_CHOICES),
        placeholder="⏱️ Change autoqueue", custom_id=f"settings|autoqueue|{owner}|{page}",
    )
    blocked_select = ipy.UserSelectMenu(
        placeholder="🚫 Select blocked challengers",
        custom_id=f"settings|blocked|{owner}|{page}|{blocked_version(page, shown)}",
        min_values=0, max_values=BLOCKED_SELECT_MAX,
        default_values=[SelectDefaultValues(client=None, id=int(user), type="user") for user in shown] or None,
    )
    toggles = ipy.ActionRow(
        ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                   label="Disable Challenges" if player.challenge else "Enable Challenges",
                   custom_id=f"settings|challenges|{owner}|{'off' if player.challenge else 'on'}|{page}"),
        ipy.Button(style=ipy.ButtonStyle.SECONDARY,
                   label="Disable Capital Peak" if player.capital_peak_enabled else "Enable Capital Peak",
                   custom_id=f"settings|capital_peak|{owner}|{'off' if player.capital_peak_enabled else 'on'}|{page}"),
    )
    contents.append(ipy.TextDisplayComponent(v2_footer_text()))
    return [ipy.ContainerComponent(*contents, accent_color=embed_color()),
            ipy.ActionRow(autoqueue_select), ipy.ActionRow(blocked_select), toggles]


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


# The stored fields a district change reads and replaces.
PRESET_FIELDS = ("district_presets", "secondary_district_presets")


def _stored_presets(stored: dict, field: str) -> list[str | None]:
    """A stored preset list as three slots; a document without the field, or with null, has none set."""
    return (list(stored.get(field) or []) + [None, None, None])[:3]


def district_changes(stored: dict, slot: int, value: str) -> dict[str, list[str | None]] | None:
    """The `$set` of both whole preset lists for choosing `value` in a slot, from the stored document's fields;
    None when the slot does not offer it.

    Whole lists, never `district_presets.0`: on a document without the field, Mongo would store `{"0": ...}`,
    which no longer loads as a Player.
    """
    district = None if value == NO_PRESET else value
    if district is not None and district not in DISTRICT_SLOTS[slot]:
        return None
    districts, fallbacks = (_stored_presets(stored, field) for field in PRESET_FIELDS)
    # A fallback belongs to the district it replaces; choosing another district drops it.
    if district != districts[slot]:
        fallbacks[slot] = None
    districts[slot] = district
    return dict(zip(PRESET_FIELDS, (districts, fallbacks)))


def fallback_changes(stored: dict, slot: int, value: str) -> dict[str, list[str | None]] | None:
    """The `$set` of both whole preset lists for a fallback; None when the slot's district no longer takes one or
    does not offer it."""
    source, options = FALLBACKS.get(slot, (None, ()))
    districts, fallbacks = (_stored_presets(stored, field) for field in PRESET_FIELDS)
    if districts[slot] != source or value not in options:
        return None
    fallbacks[slot] = value
    return dict(zip(PRESET_FIELDS, (districts, fallbacks)))
