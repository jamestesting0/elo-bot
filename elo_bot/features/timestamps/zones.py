import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from importlib.resources import files
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from elo_bot.core.timestamp_scan import written_zone


_COUNTRY_NAMES: Final = {"GB": "United Kingdom", "KR": "South Korea", "KP": "North Korea"}
_POPULAR_ZONES: Final = (
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu",
    "America/Toronto", "America/Winnipeg", "America/Edmonton", "America/Vancouver", "America/Halifax", "America/St_Johns",
    "Australia/Sydney", "Australia/Brisbane", "Australia/Adelaide", "Australia/Perth", "Europe/Berlin",
)
_PRIORITY: Final = {key: rank for rank, key in enumerate(_POPULAR_ZONES)}
_STARTING_ZONES: Final = ("America/New_York", "America/Los_Angeles", "Europe/London", "Europe/Berlin",
                          "America/Toronto", "Asia/Kolkata", "Australia/Sydney", "Asia/Tokyo", "UTC")
_ABBREVIATIONS: Final = {"CET": "UTC+01:00", "CEST": "UTC+02:00", "EST": "UTC-05:00", "EDT": "UTC-04:00",
                         "PST": "UTC-08:00", "PDT": "UTC-07:00", "JST": "UTC+09:00"}
_OFFSET_START: Final = re.compile(r"(?:UTC|GMT)?\s*[+-]")
_OFFSET: Final = re.compile(r"(?:UTC|GMT)?\s*([+-])\s*([0-9]{1,2})(?::?([0-9]{2}))?")
type TimeZone = ZoneInfo | timezone
_NEW_YORK, _CHICAGO, _LOS_ANGELES, _KOLKATA = "America/New_York", "America/Chicago", "America/Los_Angeles", "Asia/Kolkata"
# Places chat names that the zone list files under another city, or countries with several clocks where chat
# means the mainland one.
_PLACE_ZONES: Final = {
    "spain": "Europe/Madrid", "portugal": "Europe/Lisbon", "china": "Asia/Shanghai", "brazil": "America/Sao_Paulo",
    "mexico": "America/Mexico_City", "indonesia": "Asia/Jakarta", "chile": "America/Santiago",
    "new zealand": "Pacific/Auckland", "nz": "Pacific/Auckland", "ukraine": "Europe/Kyiv",
    "ecuador": "America/Guayaquil", "korea": "Asia/Seoul",
    "ph": "Asia/Manila", "sg": "Asia/Singapore", "hk": "Asia/Hong_Kong", "kl": "Asia/Kuala_Lumpur",
    "uae": "Asia/Dubai", "abu dhabi": "Asia/Dubai", "ksa": "Asia/Riyadh", "jeddah": "Asia/Riyadh",
    "ny": _NEW_YORK, "nyc": _NEW_YORK, "dc": _NEW_YORK, "boston": _NEW_YORK, "miami": _NEW_YORK,
    "atlanta": _NEW_YORK, "florida": _NEW_YORK, "texas": _CHICAGO, "houston": _CHICAGO, "dallas": _CHICAGO,
    "austin": _CHICAGO, "la": _LOS_ANGELES, "sf": _LOS_ANGELES, "san francisco": _LOS_ANGELES,
    "seattle": _LOS_ANGELES, "las vegas": _LOS_ANGELES, "california": _LOS_ANGELES, "arizona": "America/Phoenix",
    "hawaii": "Pacific/Honolulu", "alaska": "America/Anchorage",
    "delhi": _KOLKATA, "new delhi": _KOLKATA, "mumbai": _KOLKATA, "bangalore": _KOLKATA, "bengaluru": _KOLKATA,
    "chennai": _KOLKATA, "hyderabad": _KOLKATA, "lahore": "Asia/Karachi", "islamabad": "Asia/Karachi",
    "munich": "Europe/Berlin", "hamburg": "Europe/Berlin", "frankfurt": "Europe/Berlin",
    "manchester": "Europe/London", "barcelona": "Europe/Madrid", "milan": "Europe/Rome", "osaka": "Asia/Tokyo",
    "beijing": "Asia/Shanghai", "shenzhen": "Asia/Shanghai",
}
_DEMONYMS: Final = {
    "german": "germany", "british": "united kingdom", "english": "united kingdom", "french": "france",
    "spanish": "spain", "portuguese": "portugal", "italian": "italy", "dutch": "netherlands", "polish": "poland",
    "swedish": "sweden", "turkish": "turkey", "greek": "greece", "indian": "india", "pakistani": "pakistan",
    "japanese": "japan", "korean": "korea", "chinese": "china", "filipino": "philippines", "thai": "thailand",
    "vietnamese": "vietnam", "indonesian": "indonesia", "brazilian": "brazil", "mexican": "mexico",
    "australian": "australia", "canadian": "canada", "russian": "russia",
}
_OFFSET_PROBES: Final = (datetime(2026, 1, 15, 12), datetime(2026, 7, 15, 12))


def _search_text(text: str) -> str:
    text = "".join(character for character in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(character))
    return " ".join("".join(character if character.isalnum() else " " for character in text).split())


@dataclass(frozen=True, slots=True)
class ZoneChoice:
    key: str
    label: str
    exact_terms: tuple[str, ...]
    search_terms: tuple[str, ...]


@cache
def _directory() -> tuple[ZoneChoice, ...]:
    resource = files("tzdata.zoneinfo")
    countries = dict(line.split("\t", 1) for line in (resource / "iso3166.tab").read_text(encoding="utf-8").splitlines()
                     if line and not line.startswith("#"))
    rows = [line.split("\t", 3) for line in (resource / "zone.tab").read_text(encoding="utf-8").splitlines()
            if line and not line.startswith("#")]
    zones_per_country = Counter(row[0] for row in rows)
    zones = [ZoneChoice("UTC", "UTC", ("utc", "gmt", "z"), ("utc", "coordinated", "universal", "time"))]
    for code, _, key, *notes in rows:
        country = _COUNTRY_NAMES.get(code, countries[code])
        city = key.rsplit("/", 1)[-1].replace("_", " ")
        region = notes[0].split(" (")[0] if notes else ""
        region_label = f"{region} ({city})" if code == "US" and region and region != city else city
        label = f"{country} · {region_label}" if zones_per_country[code] > 1 else country
        aliases = "UK Britain England" if code == "GB" else "USA US America" if code == "US" else ""
        exact_terms = tuple(_search_text(term) for term in (country, city, code, key, *aliases.split()))
        search_terms = tuple(_search_text(f"{country} {code} {city} {region} {aliases}").split())
        zones.append(ZoneChoice(key, label[:100], exact_terms, search_terms))
    return tuple(sorted(zones, key=lambda zone: (_PRIORITY.get(zone.key, len(_PRIORITY)), zone.label)))


def _offset_zone(text: str) -> timezone | None:
    if (offset := _OFFSET.fullmatch(text)) is None:
        return None
    hours, minutes = int(offset[2]), int(offset[3] or 0)
    if hours >= 24 or minutes >= 60:
        return None
    delta = timedelta(hours=hours, minutes=minutes)
    return timezone(delta if offset[1] == "+" else -delta)


def load_zone(key: str) -> TimeZone:
    if offset := _offset_zone(key):
        return offset
    return ZoneInfo(key)


def find_zones(query: str) -> tuple[ZoneChoice, ...]:
    offset_text = query.strip().upper().replace("−", "-")
    if offset_text in _ABBREVIATIONS:
        key = _ABBREVIATIONS[offset_text]
        return (ZoneChoice(key, f"{offset_text} · {key}", (), ()),)
    if _OFFSET_START.match(offset_text):
        offset = _offset_zone(offset_text)
        return (ZoneChoice(str(offset), str(offset), (), ()),) if offset is not None else ()
    normalized = _search_text(query)
    exact = tuple(zone for zone in _directory() if normalized in zone.exact_terms)
    if exact:
        return exact
    if "/" in query:
        try:
            key = str(ZoneInfo(query.strip()))
        except (ValueError, ZoneInfoNotFoundError):
            prefix = query.strip().casefold()
            return tuple(zone for zone in _directory() if zone.key.casefold().startswith(prefix))
        return (ZoneChoice(key, key, (), ()),)
    words = normalized.split()
    if not words:
        by_key = {zone.key: zone for zone in _directory()}
        return tuple(by_key[key] for key in _STARTING_ZONES)
    return tuple(zone for zone in _directory()
                 if all(any(term.startswith(word) for term in zone.search_terms) for word in words))


def pick_zone(query: str) -> ZoneChoice | None:
    matches = find_zones(query)
    return matches[0] if len(matches) == 1 else None


def place_zones(name: str) -> tuple[ZoneInfo, ...]:
    """Every zone a city or country written before "time" can mean, such as "London time" or "German time"."""
    term = _search_text(name)
    term = _DEMONYMS.get(term, term)
    if term in _PLACE_ZONES:
        return (ZoneInfo(_PLACE_ZONES[term]),)
    if len(term) < 3:
        return ()
    zones = [ZoneInfo(zone.key) for zone in _directory() if term in zone.exact_terms]
    # Germany lists Berlin and Busingen; zones that always show the same clock count as one.
    if len({tuple(zone.utcoffset(probe) for probe in _OFFSET_PROBES) for zone in zones}) == 1:
        return zones[:1]
    return tuple(zones)


def zone_for_input(text: str) -> str | None:
    """Resolve a typed zone the way message times read it, so `EST` follows New York's daylight saving."""
    if (zone := written_zone(text)) is not None:
        return str(zone)
    if len(zones := place_zones(text)) == 1:
        return str(zones[0])
    selection = pick_zone(text)
    return selection.key if selection else None
