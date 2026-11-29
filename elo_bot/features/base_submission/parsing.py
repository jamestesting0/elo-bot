import re
from urllib.parse import parse_qs, urlsplit

from elo_bot.config.game import DISTRICT_CODES_REVERSED


_CAPITAL_LAYOUT_ID = re.compile(r"TH[0-9]+:CC:([0-9]+):[A-Za-z0-9_-]+")


def parse_base_district(link: str) -> str | None:
    try:
        url = urlsplit(link)
    except ValueError:
        return None
    if url.scheme != "https" or url.netloc != "link.clashofclans.com" or url.fragment:
        return None
    params = parse_qs(url.query, keep_blank_values=True)
    layouts = params.get("id", [])
    if params.get("action") != ["OpenLayout"] or len(layouts) != 1:
        return None
    layout = _CAPITAL_LAYOUT_ID.fullmatch(layouts[0])
    return DISTRICT_CODES_REVERSED.get(f"3A{layout[1]}") if layout else None
