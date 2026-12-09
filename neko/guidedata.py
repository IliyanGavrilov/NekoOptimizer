# The in-game Cat Guide arrangement per region, from the wiki's bot-maintained
# Cat_Guide/Units page: rarity sections sub-grouped by unlock source, an order the
# game data itself never states. Names are resolved onto catalogue unit ids.

import json
import re
import time
import urllib.error
from collections.abc import Iterable, Mapping
from datetime import date, timedelta
from functools import cache
from pathlib import Path

from neko.bcdata import _get, load_records
from neko.region import DEFAULT_REGION
from neko.tierdata import _normalize

GUIDE_API = (
    "https://battlecats.miraheze.org/w/api.php"
    "?action=parse&page=Cat_Guide/Units&prop=wikitext&format=json&formatversion=2"
)
# Miraheze turns generic clients away from data-centre addresses; its user-agent policy
# asks bots to name themselves and where to find them.
_WIKI_AGENT = "NekoOptimizer/1.0 (+https://github.com/IliyanGavrilov/NekoOptimizer)"
GUIDE_PATH = Path(__file__).parent / "data" / "guide_order.json"
# The wiki refuses data-centre runners most days. While units are missing from the guide,
# a refused fetch waits and tries again before giving up.
_REFUSED_WAIT = 300  # seconds between attempts
# The wiki lists a new unit some days after its release, so a guide read this recently
# is as complete as the page; only an older one is worth waiting on the wiki for.
_FRESH = timedelta(days=3)
# Unreleased units carry their file name ("730_1", "771-1") until they get one.
_PLACEHOLDER = re.compile(r"\d+[-_]\d+")

# The page's tabber labels onto our region codes.
_REGIONS = {
    "English Version": "en",
    "Japanese Version": "jp",
    "Korean Version": "kr",
    "Taiwanese Version": "tw",
}

_CATGUIDE = re.compile(r"\{\{CatGuide\|(.*?)\}\}", re.S)
_TAB_LABEL = re.compile(r"([A-Za-z]+ Version)=")

# Wiki spellings whose catalogue counterparts differ beyond normalization: the page
# suffixes the two same-named Cat Bros units with their rarity, and respells Newton.
_ALIASES = {
    "cat bros ex": 108,
    "cat bros r": 501,
    "master of logic newtone": 801,
}


def _key(name: str) -> str:
    """The match key: tierdata's normalization plus a fullwidth-ampersand fold (the
    catalogue spells collab duos with ＆, the wiki with &)."""
    return _normalize(name.replace("＆", "&"))


def parse_guide(wikitext: str) -> dict[str, list[str]]:
    """Region code to its ordered unit names from the page's tabber sections."""
    labels = [(match.start(), match.group(1)) for match in _TAB_LABEL.finditer(wikitext)]
    if not labels:
        return {}
    bounds = [start for start, _ in labels[1:]] + [len(wikitext)]

    regions = {}
    for (start, label), end in zip(labels, bounds, strict=True):
        region = _REGIONS.get(label)
        match = _CATGUIDE.search(wikitext, start, end)
        if region and match:
            regions[region] = [name.strip() for name in match.group(1).split("|") if name.strip()]

    return regions


def resolve_names(
    names: Iterable[str], records: Iterable[Mapping] | None = None
) -> tuple[list[int], list[str]]:
    """The names as ordered catalogue unit ids, plus the names that didn't resolve
    (region-exclusive units the catalogue doesn't carry)."""
    records = load_records() if records is None else records
    by_name = {_key(record["name"]): record["id"] for record in records}

    ids, unmatched = [], []
    for name in names:
        unit_id = _ALIASES.get(_key(name), by_name.get(_key(name)))
        if unit_id is None:
            unmatched.append(name)
        elif unit_id not in ids:
            ids.append(unit_id)

    return ids, unmatched


class GuideLayoutError(ValueError):
    """The wiki's Cat Guide page parsed to nothing usable."""


def missing_units(guide: Mapping, records: Iterable[Mapping]) -> list[str]:
    """Named units newer than the newest the committed guide lists: the ones the site
    can't place until the wiki adds them."""
    newest = max((unit_id for order in guide["regions"].values() for unit_id in order), default=-1)
    return [
        record["name"]
        for record in records
        if record["id"] > newest and not _PLACEHOLDER.fullmatch(record["name"])
    ]


def read_recently(guide: Mapping, today: date) -> bool:
    """Whether the committed guide was read from the wiki within the last few days."""
    return today - date.fromisoformat(guide["fetched"]) <= _FRESH


def _wikitext(attempts: int) -> str:
    """The guide page's wikitext, trying up to *attempts* times while the wiki refuses."""
    for attempt in range(1, attempts + 1):
        try:
            return json.loads(_get(GUIDE_API, _WIKI_AGENT))["parse"]["wikitext"]
        except urllib.error.HTTPError as error:
            if error.code != 403 or attempt == attempts:
                raise
        time.sleep(_REFUSED_WAIT)


def refresh(attempts: int = 1) -> dict[str, tuple[int, list[str]]]:
    """Rebuild guide_order.json from the wiki; returns each region's resolved count
    and the names that didn't match (for alias curation). Every tab of the page names
    its units in English - only the ORDER is per region - so they all resolve against
    the English catalogue, and the unit ids that come out are version-independent. An
    empty parse fails the refresh and keeps the committed file."""
    wikitext = _wikitext(attempts)
    regions = parse_guide(wikitext)
    if not regions:
        raise GuideLayoutError("The Cat Guide page has no order tabs: the wiki layout changed.")
    records = load_records(DEFAULT_REGION)

    resolved, report = {}, {}
    for region, names in sorted(regions.items()):
        ids, unmatched = resolve_names(names, records)
        if not ids:
            raise GuideLayoutError(f"{region}: the Cat Guide order resolved no units.")
        resolved[region] = ids
        report[region] = (len(ids), unmatched)

    document = {"source": GUIDE_API, "fetched": date.today().isoformat(), "regions": resolved}
    GUIDE_PATH.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    return report


@cache
def load_guide(path: Path = GUIDE_PATH) -> dict:
    """The committed guide-order document. Memoized: the file only changes on a
    re-fetch (a fresh process), and every caller treats it read-only."""
    return json.loads(path.read_text(encoding="utf-8"))
