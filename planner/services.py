import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import cache
from itertools import accumulate, combinations
from typing import NamedTuple
from urllib.parse import quote

from django.db import models, transaction
from django.utils.formats import date_format
from django.utils.translation import (
    gettext,
    gettext_noop,
    ngettext,
    ngettext_lazy,
    pgettext_lazy,
)

from neko.bcdata import load_records
from neko.catalogue import match_names, name_index
from neko.gachadata import (
    GachaEventRow,
    build_banner,
    load_events,
    load_pools,
    load_series,
    load_tickets,
    load_titles,
)
from neko.gamedata import (
    CANNON_MATERIALS,
    CANNON_Z_MATERIALS,
    load_cannons,
    load_combos,
    load_evolve,
    load_items,
    load_talents,
)
from neko.graph import BannerGraph, build_graphs, stream_index
from neko.models import (
    CATFOOD_PER_DRAW,
    GACHA_RARITIES,
    BannerRolls,
    Leg,
    Path,
    Pull,
    Rarity,
    State,
    future_uber_banner,
    future_uber_label,
    is_future_uber,
)
from neko.normal import (
    BANNERS_BY_KEY,
    LIL_CATS,
    NORMAL_BANNERS,
    NORMAL_CATS,
    SEEKABLE_KEYS,
    UPGRADES,
    NormalBanner,
    landing,
    roll_normal,
)
from neko.normal_plan import CHEAP_KEYS, plan_normal
from neko.region import DEFAULT_REGION
from neko.region import current as active_region
from neko.roller import (
    DEFAULT_COUNT,
    RollResult,
    catalogue_banners,
    roll_active,
    roll_selected,
    select_events,
    units_from_records,
)
from neko.search import astar, beam_search, obtainable
from neko.statsdata import load_stats
from neko.subsets import SubsetPlan, solve_subsets
from neko.tierdata import TIER_ORDER, load_tiers
from planner.catalogue_cache import bump_catalogue, catalogue_cached
from planner.engine_text import engine_text
from planner.forms import MAX_TRACK_LENGTH
from planner.models import Banner, CannonPlan, Cat, Profile, TalentPlan, Unit, UnitPlan

RARITY_ORDER = ["Normal", "Special", "Rare", "Super Rare", "Uber Super Rare", "Legend Rare"]

WIKI_BASE = "https://battlecats.miraheze.org/wiki/"

# The wiki titles every cat page '{name} ({rarity} Cat)' and its rarity labels differ
# from the game's internal names (internal 'Uber Super Rare' -> wiki 'Uber Rare').
_WIKI_RARITY = {
    Rarity.NORMAL.value: "Normal Cat",
    Rarity.SPECIAL.value: "Special Cat",
    Rarity.RARE.value: "Rare Cat",
    Rarity.SUPER_RARE.value: "Super Rare Cat",
    Rarity.UBER_SUPER_RARE.value: "Uber Rare Cat",
    Rarity.LEGEND_RARE.value: "Legend Rare Cat",
}


def wiki_url(name: str, rarity: str = "") -> str:
    """The unit's Battle Cats Wiki (Miraheze) page URL; if the rarity is unknown it falls
    back to just the name, with no rarity in brackets."""
    label = _WIKI_RARITY.get(rarity)
    # The catalogue spells collab duos with a fullwidth ampersand and the wiki with a
    # plain one (Kano ＆ Souma), the same fold guidedata does to match those names.
    title = (f"{name} ({label})" if label else name).replace("＆", "&")

    # MediaWiki resolves '&' literally in a page-title path (e.g. Bunny_&_Canard);
    # percent-encoding it to %26 lands on a nonexistent page, so keep it unescaped.
    return WIKI_BASE + quote(title.replace(" ", "_"), safe="()'&")


@cache
def _english_names() -> dict[int, str]:
    """{unit_id: name} from the English catalogue. Unit ids are the same in every game
    version, so this is how a localized region reaches an English-titled page."""
    return {record["id"]: record["name"] for record in load_records(DEFAULT_REGION)}


# A page title the English wiki could carry: unreleased units still answer to their id
# ("789-2"), and one unit the English files never translated keeps its Japanese name.
_HAS_ENGLISH_NAME = re.compile(r"[A-Za-z]")


def wiki_unit_url(unit_id: int, name: str, rarity: str = "") -> str:
    """The unit's wiki page, or "" when the wiki can have none. The wiki is English-only:
    a localized catalogue name builds a title that doesn't exist there, so every other
    region looks the page up by the English name for the same unit id - and a unit the
    English version never got (a Japan-only collab) has no page to link at all."""
    english = name if active_region() == DEFAULT_REGION else _english_names().get(unit_id, "")
    return wiki_url(english, rarity) if _HAS_ENGLISH_NAME.search(english) else ""


_TIER_RANK = {tier: rank for rank, tier in enumerate(TIER_ORDER)}

_BOOST_LABEL = {
    "UF": gettext_noop("Ultra Form"),
    "UT": gettext_noop("Ultra Talents"),
    "T": gettext_noop("True Form"),
}


def tier_badges(doc=None) -> dict[int, dict]:
    """{unit_id: badge} from the committed tier list. A badge is the unit's base
    placement plus, when the Ultra Form / Ultra Talents entry ranks strictly higher,
    that placement as the "up" hint ("B, but SS with Ultra Form")."""
    doc = load_tiers() if doc is None else doc
    base: dict[int, str] = {}
    boosted: dict[int, tuple[str, str]] = {}
    for row in doc["tiers"]:
        for entry in row["entries"]:
            unit_id = entry["unit_id"]
            if unit_id is None:
                continue
            if entry["boost"] is None:
                base.setdefault(unit_id, row["tier"])
            else:
                held = boosted.get(unit_id)
                if held is None or _TIER_RANK[row["tier"]] < _TIER_RANK[held[0]]:
                    boosted[unit_id] = (row["tier"], entry["boost"])

    badges = {}
    for unit_id, tier in base.items():
        badge = {"tier": tier, "up": None, "up_note": "", "uid": unit_id}
        up = boosted.get(unit_id)
        if up is not None and _TIER_RANK[up[0]] < _TIER_RANK[tier]:
            badge["up"] = up[0]
            badge["up_note"] = gettext("%(tier)s with %(boost)s") % {
                "tier": up[0],
                "boost": gettext(_BOOST_LABEL[up[1]]),
            }
        badges[unit_id] = badge

    return badges


def tier_list_rows(doc=None) -> list[dict]:
    """The tier-list page rows: tiers.json in page order, each entry gaining a dimmed
    flag when the same unit ranks strictly higher through a UF/UT entry (the source
    list greys those out)."""
    doc = load_tiers() if doc is None else doc
    best_boost: dict[int, int] = {}
    for row in doc["tiers"]:
        for entry in row["entries"]:
            if entry["unit_id"] is not None and entry["boost"] is not None:
                rank = _TIER_RANK[row["tier"]]
                best_boost[entry["unit_id"]] = min(rank, best_boost.get(entry["unit_id"], rank))

    return [
        {
            "tier": row["tier"],
            "band": row["tier"][0],
            "entries": [
                {
                    **entry,
                    "dimmed": entry["boost"] is None
                    and best_boost.get(entry["unit_id"], len(TIER_ORDER)) < _TIER_RANK[row["tier"]],
                }
                for entry in row["entries"]
            ],
        }
        for row in doc["tiers"]
    ]


def tier_list_index(doc=None) -> list[tuple[str, list[dict]]]:
    """The per-set lists as ``[(category, [{"label", "slug", "fetched"}])]`` in the source
    site's nav order, for the tier page's list picker and the sitemap."""
    doc = load_tiers() if doc is None else doc
    grouped: dict[str, list[dict]] = {}
    for entry in doc.get("lists", ()):
        slug = entry["path"].removeprefix("/tier-lists/")
        grouped.setdefault(entry["category"], []).append(
            {"label": tier_set_label(entry), "slug": slug, "fetched": entry["fetched"]}
        )

    return list(grouped.items())


def tier_list_doc(slug: str, doc=None) -> dict | None:
    """One per-set list's document by its "<category>/<name>" slug, or None."""
    doc = load_tiers() if doc is None else doc
    for entry in doc.get("lists", ()):
        if entry["path"] == f"/tier-lists/{slug}":
            return entry

    return None


def unit_stats(unit_id: int, doc=None) -> dict | None:
    """The unit's per-form stat blocks (and the level they're quoted at) from the
    committed stats document; None when the unit has no stats."""
    doc = load_stats() if doc is None else doc
    for unit in doc["units"]:
        if unit["id"] == unit_id:
            return {"level": doc["level"], "forms": unit["forms"]}

    return None


# Platinum/Legend run on their own scarce tickets, not catfood, so the optimizer funds them
# from dedicated per-capsule pools rather than modelling them as ordinary catfood gacha. Match
# the ticket-capsule PHRASE, not a bare "legend"/"platinum" - loads of ordinary banners
# (Evangelion's "Limited Legend", the fests' "Legend Rare drop rate") mention the word. Each
# version names the two capsules its own way; every phrase here selects exactly the runs whose
# pool carries the matching ticket item (29/145) in that version's schedule.
_CURRENCY_KEYWORDS = (
    ("platinum capsules", "platinum"),
    ("プラチナガチャ", "platinum"),
    ("白金轉蛋", "platinum"),
    ("플래티넘 뽑기", "platinum"),
    ("legend capsules", "legend"),
    ("レジェンドガチャ", "legend"),
    ("傳說轉蛋", "legend"),
    ("레전드 뽑기", "legend"),
)


def banner_currencies(names: Iterable[str]) -> dict[str, str]:
    """Map each Platinum/Legend Capsules banner (matched by name) to its ticket currency
    ("platinum"/"legend") - the scarce pool the search funds its pulls from. Ordinary
    banners aren't listed (they run on rare tickets/catfood)."""
    currencies = {}
    for name in names:
        lowered = name.lower()
        for keyword, currency in _CURRENCY_KEYWORDS:
            if keyword in lowered:
                currencies[name] = currency
                break

    return currencies


def fetch_banners(
    seed: int,
    count: int = DEFAULT_COUNT,
    last_cat: str = "",
    simulate_guaranteed: int = 0,
    future_ubers: Mapping[str, int] | None = None,
) -> RollResult:
    """Roll the active banners for a seed locally (no godfat). ``last_cat`` is the pull
    you got just before this view (the dupe memory) - it can dupe a first cell.
    ``simulate_guaranteed`` (a roll count) forces a guaranteed column onto banners without
    one; ``future_ubers`` maps a banner name to how many unreleased placeholders pad ITS
    uber pool."""
    return roll_active(
        seed,
        count=count,
        last_cat=last_cat,
        simulate_guaranteed=simulate_guaranteed,
        future_ubers=future_ubers,
    )


def fetch_catalogue() -> RollResult:
    """Every scheduled banner's droppable cats, straight from the gacha pools."""
    return catalogue_banners()


# How far back Recently ended reaches in the seed finder's banner dropdown: far
# enough to seek on a run that closed while you were noting your pulls down, without
# shipping the ~2000-row full history the picker lazy-loads.
_SEEK_PAST_DAYS = 120


def seek_run_choices(events=None, today=None) -> list:
    """The seed finder's banner picker rows as
    ``[(group label, [(value, title, name, Run)])]``, one pinned
    "start|name" value per run - the SAME runs, titles and grouping as the planner's
    picker (_effective_runs caps a recurring run at its next rerun, so the permanent
    capsules appear once as their current session, not once per scheduled rerun;
    ``title`` is the set display name with the run's marketing text as the subtitle).
    Available now leads (the pulls being entered were just made in-game); Upcoming
    covers pre-planning, and the recent past a run that ended since rolling."""
    today = today or date.today()
    events = events if events is not None else load_events()
    titles = banner_titles(events=events)
    cutoff = today - timedelta(days=_SEEK_PAST_DAYS)

    def option(event, start, end):
        title = titles.get(event.pool_id, "") or event.name
        return (f"{event.start}|{event.name}", title, event.name, Run(start, end))

    runs = _effective_runs(events)
    live = [option(e, start, end) for e, start, end in runs if start <= today <= end]
    upcoming = [option(e, start, end) for e, start, end in runs if start > today]
    past = [
        option(e, start, end)
        for e, start, end in sorted(runs, key=lambda run: run[2], reverse=True)
        if cutoff <= end < today
    ]

    return [
        (gettext_noop("Available now"), live),
        (gettext_noop("Upcoming"), upcoming),
        (gettext_noop("Recently ended"), past),
    ]


def seek_banner(selection: str, events=None, pools=None, units=None):
    """The rollable banner a seed-finder selection means ("start|name" pins a run,
    like the picker), or None when the schedule doesn't know it."""
    events = events if events is not None else load_events()
    chosen = select_events(events, [selection])
    if not chosen:
        return None

    pools = pools if pools is not None else load_pools()
    units = units if units is not None else units_from_records()

    return build_banner(chosen[0], pools, units)


def seek_pool_groups(banner) -> list[dict]:
    """The banner's pools as the seed finder's roll options, one group per rollable
    rarity: each option's value is the "rarity index:slot" pair a posted roll uses."""
    return [
        {
            "rarity": str(rarity),
            "label": gettext(str(rarity)),
            "options": [
                {"value": f"{index}:{slot}", "label": name}
                for slot, name in enumerate(banner.pool(rarity))
            ],
        }
        for index, rarity in enumerate(GACHA_RARITIES)
        if banner.pool(rarity)
    ]


def fetch_for_banners(
    seed: int,
    names: Iterable[str],
    count: int = DEFAULT_COUNT,
    last_cat: str = "",
    simulate_guaranteed: int = 0,
    future_ubers: Mapping[str, int] | None = None,
) -> RollResult:
    """Roll just the chosen banners for a seed locally. ``last_cat``,
    ``simulate_guaranteed`` and ``future_ubers`` work like in fetch_banners."""
    return roll_selected(
        seed,
        names,
        count=count,
        last_cat=last_cat,
        simulate_guaranteed=simulate_guaranteed,
        future_ubers=future_ubers,
    )


# The schedule starts years after launch, so in its first year every older cat still
# shows up "for the first time" as its banner or season comes round again.
DEBUT_WARMUP = timedelta(days=365)


def _releases(events) -> list:
    """The runs that can bring a unit into the game: Platinum/Legend Capsules only reprint
    units released elsewhere (usually starting the same day), so they never count."""
    capsules = banner_currencies({event.name for event in events})
    return [event for event in events if event.name not in capsules]


def _debut_dates(events, pools, units) -> dict[str, date]:
    """Each gacha unit's first appearance: the earliest start of any event carrying it."""
    debut: dict[str, date] = {}
    for event in events:
        for unit_id in pools.get(event.pool_id, ()):
            if unit_id in units:
                name = units[unit_id][0]
                if name not in debut or event.start < debut[name]:
                    debut[name] = event.start

    return debut


def run_debuts(events=None, pools=None, units=None) -> dict[str, list[str]]:
    """Per event id, the units that run brings to the game for the first time - any
    rarity, rarest first - so a picker row can call out what's actually new on it.
    Runs in the history's first year claim none: their "new" cats are mostly older."""
    events = _releases(load_events() if events is None else events)
    pools = load_pools() if pools is None else pools
    units = units_from_records() if units is None else units
    debut = _debut_dates(events, pools, units)
    rank = {rarity.value: i for i, rarity in enumerate(GACHA_RARITIES)}
    known_from = min((event.start for event in events), default=date.min) + DEBUT_WARMUP

    added: dict[str, list[str]] = {}
    for event in events:
        if event.start < known_from:
            continue
        new = {
            units[u]
            for u in pools.get(event.pool_id, ())
            if u in units and units[u][1] in rank and debut[units[u][0]] == event.start
        }
        if new:
            added[event.event_id] = [
                name for name, rarity in sorted(new, key=lambda nr: (-rank[nr[1]], nr[0]))
            ]

    return added


@cache
def _region_run_debuts(region: str) -> dict[str, list[str]]:
    return run_debuts()


def live_run_debuts() -> dict[str, list[str]]:
    """``run_debuts`` for the live committed data, memoized per region like banner_debuts."""
    return _region_run_debuts(active_region())


def newly_added_ubers(events=None, pools=None, units=None) -> dict[str, set[str]]:
    """Per banner, the ubers making their game DEBUT with that run - the game's "New
    units added" set. Debut means no event anywhere started earlier carrying the unit:
    a returning banner absorbs whatever premiered elsewhere since its last run (festival
    banners usually debut units months before a series banner picks them up), and none
    of that counts as new here. Keyed by run name via each name's latest run (how the
    roller keys banners), so a track cell can flag an uber that debuts on the banner
    it's rolled on."""
    events = _releases(load_events() if events is None else events)
    pools = load_pools() if pools is None else pools
    units = units_from_records() if units is None else units

    def ubers(pool_id: int) -> set[str]:
        return {
            units[u][0]
            for u in pools.get(pool_id, ())
            if u in units and units[u][1] == Rarity.UBER_SUPER_RARE.value
        }

    debut = _debut_dates(events, pools, units)
    latest: dict[str, GachaEventRow] = {}
    for event in events:
        held = latest.get(event.name)
        if held is None or event.start > held.start:
            latest[event.name] = event

    added: dict[str, set[str]] = {}
    for event in latest.values():
        new = {name for name in ubers(event.pool_id) if debut[name] == event.start}
        if new:
            added[event.name] = new

    return added


@cache
def _region_debuts(region: str) -> dict[str, set[str]]:
    return newly_added_ubers()


def banner_debuts() -> dict[str, set[str]]:
    """``newly_added_ubers`` for the live committed data, memoized per region: the debut map
    only shifts on a re-import (a fresh process), so the tracks/plan hot path computes the
    double-loop once instead of on every roll. Read-only downstream (build_tracks only
    membership-tests)."""
    return _region_debuts(active_region())


def _by_rarity(cats: Iterable[Cat], reverse: bool = False) -> list[tuple[str, list[Cat]]]:
    """Bin cats by rarity; cheapest-to-rarest, or rarest-first when ``reverse``.

    Blank rarities fall under 'Unknown' (always last).
    """
    bins: dict[str, list[Cat]] = {}
    for cat in cats:
        bins.setdefault(cat.rarity or "Unknown", []).append(cat)

    rank = {name: i for i, name in enumerate(RARITY_ORDER)}
    unknown = len(rank)
    ordered = sorted(bins.items(), key=lambda kv: (rank.get(kv[0], unknown), kv[0]))
    if reverse:
        known = [kv for kv in ordered if kv[0] in rank]
        rest = [kv for kv in ordered if kv[0] not in rank]
        ordered = known[::-1] + rest

    return ordered


# The Collection's alphabetical view: one section of every cat.
ALPHA_LABEL = gettext_noop("A–Z")


def collection_sections(units: Iterable[Unit]) -> list[tuple[str, list[Unit]]]:
    """Units binned by rarity in game order (Normal first, Legend Rare last), keeping
    the given order within each bin; blank rarities fall under 'Unknown', always last."""
    return _by_rarity(units)


def unit_facets(stats_doc: Mapping, combos_doc: Mapping, talents_units: Mapping) -> dict[int, dict]:
    """Per-unit collection-filter facets: the union over forms of targets ('t'),
    ability keys plus single/area ('a'), and immunities ('i'); the combo effect types
    the unit joins ('c'); and talent/Ultra-Talent flags ('n'/'u')."""
    facets = {}
    for record in stats_doc["units"]:
        targets, abilities, immune = set(), set(), set()
        for form in record["forms"]:
            targets.update(form["targets"])
            abilities.update(form["abilities"])
            abilities.add("area" if form["area"] else "single")
            immune.update(form["immune"])
        facets[record["id"]] = {
            "t": sorted(targets),
            "a": sorted(abilities),
            "i": sorted(immune),
            "c": [],
            "n": False,
            "u": False,
        }

    for combo in combos_doc["combos"]:
        for unit_id, _form in combo["units"]:
            facet = facets.get(unit_id)
            if facet is not None and combo["effect"] not in facet["c"]:
                facet["c"].append(combo["effect"])

    # JSON round-trips dict keys to strings; the committed talents document has them.
    for unit_id, slots in talents_units.items():
        facet = facets.get(int(unit_id))
        if facet is not None:
            facet["n"] = True
            facet["u"] = any(slot["ultra"] for slot in slots)

    return facets


@cache
def _region_facets(region: str) -> dict[int, dict]:
    return unit_facets(load_stats(), load_combos(), load_talents()["units"])


def collection_facets() -> dict[int, dict]:
    """unit_facets over the committed documents, memoized per region: they only change
    on a re-fetch (a fresh process), and the template serializes the result read-only."""
    return _region_facets(active_region())


# Display labels for the game's combo-effect filter groups, in NyancomboFilter order.
_COMBO_GROUP_LABELS = (
    gettext_noop("Units"),
    gettext_noop("Abilities"),
    gettext_noop("Cannon & Base"),
    gettext_noop("Money & Workers"),
    gettext_noop("Rewards"),
)


def combo_filter_groups(doc: Mapping | None = None) -> list[tuple[str, list[tuple[int, str]]]]:
    """The combo-effect picker's groups: the game's own filter groupings with display
    labels, effects the game leaves unlisted appended under 'Other'."""
    doc = load_combos() if doc is None else doc
    effects = doc["effects"]
    groups, listed = [], set()
    for index, ids in enumerate(doc["categories"]):
        label = (
            _COMBO_GROUP_LABELS[index]
            if index < len(_COMBO_GROUP_LABELS)
            else gettext_noop("Other")
        )
        groups.append((label, [(i, effects[i]) for i in ids if i < len(effects)]))
        listed.update(ids)

    unlisted = [(i, name) for i, name in enumerate(effects) if i not in listed and name]
    if unlisted:
        groups.append((gettext_noop("Other"), unlisted))

    return groups


# ---- Resources page: evolution tracker, talent NP calculator, Cat Base developer ----

_BR = re.compile(r"<br\s*/?>", re.I)
_TAG_MARKUP = re.compile(r"<[^>]+>")
_TALENT_QUOTED = re.compile(r"[\"“]([^\"”]+)[\"”]")


def talent_label(text: str) -> str:
    """A short display name for a talent from its description text: the quoted
    ability name when the text grants one, else its first line without markup."""
    head = _BR.split(text, 1)[0]
    match = _TALENT_QUOTED.search(head)
    label = match.group(1) if match else _TAG_MARKUP.sub("", head)
    return label.strip().rstrip(".")


def talent_np_steps(slot: Mapping, curves: Mapping) -> list[int]:
    """The NP to take one talent slot from nothing to each level, 0 up to its max."""
    curve = curves.get(str(slot["curve"]), [])[: slot["max"]]
    return [0, *accumulate(curve + [0] * (slot["max"] - len(curve)))]


def plannable_form(cost: Mapping, key: str) -> dict | None:
    """The tf/uf cost block when that evolution exists and needs XP or items."""
    form = cost.get(key)
    return form if form and (form["xp"] or form["items"]) else None


# The evolution materials come in families the game doles out in step: every family has
# a seed and a catfruit, the five colours have a Behemoth Stone and Gem on top, and the
# odd ones out just leave that cell empty - Epic never got a Gem, and Elder, Aku and Gold
# stop at the fruit.
EVOLVE_KINDS = (
    pgettext_lazy("evolution material", "Seed"),
    pgettext_lazy("evolution material", "Catfruit"),
    pgettext_lazy("evolution material", "B. Stone"),
    pgettext_lazy("evolution material", "B. Gem"),
)
EVOLVE_FAMILIES = (
    (pgettext_lazy("material colour", "Purple"), (30, 35, 167, 179)),
    (pgettext_lazy("material colour", "Red"), (31, 36, 168, 180)),
    (pgettext_lazy("material colour", "Blue"), (32, 37, 169, 181)),
    (pgettext_lazy("material colour", "Green"), (33, 38, 170, 182)),
    (pgettext_lazy("material colour", "Yellow"), (34, 39, 171, 183)),
    (pgettext_lazy("material colour", "Epic"), (43, 40, 184, None)),
    (pgettext_lazy("material colour", "Elder"), (41, 42, None, None)),
    (pgettext_lazy("material colour", "Aku"), (160, 161, None, None)),
    (pgettext_lazy("material colour", "Gold"), (164, 44, None, None)),
)

# The base materials pair up the same way: a regular grade for the cannons, a Z grade for
# the foundations and styles. Both sit in castle-recipe column order, so they zip.
BUILD_KINDS = (
    pgettext_lazy("base material", "Material"),
    pgettext_lazy("base material", "Z Material"),
)

# Display rank per item id. The grids above read down their columns, so a cost list
# sorted by this groups every seed, then every catfruit, and so on - and a card's list
# comes out in the same order as the overview's rows.
_MATERIAL_ORDER = {
    item_id: kind * 100 + family
    for family, (_, ids) in enumerate(EVOLVE_FAMILIES)
    for kind, item_id in enumerate(ids)
    if item_id
} | {
    item_id: 1000 + grade * 100 + index
    for grade, ids in enumerate((CANNON_MATERIALS, CANNON_Z_MATERIALS))
    for index, item_id in enumerate(ids)
}


def _named_items(counts: Mapping[int, int]) -> list[dict]:
    """One display row per material, in grid order: the id its icon hangs off, how many
    are needed, and the item's name (the icon's hover label and its text fallback)."""
    names = load_items()["items"]
    ordered = sorted(counts.items(), key=lambda pair: (_MATERIAL_ORDER.get(pair[0], 9999), pair[0]))

    return [
        {"id": item_id, "count": count, "name": names.get(str(item_id), f"Item {item_id}")}
        for item_id, count in ordered
    ]


def _grid(families: Iterable[tuple[str, Iterable[int]]], kinds: Iterable[str], counts: Mapping):
    """One overview table: a row per material family, a cell per kind. A cell is None
    where the game has no such item, and a family with nothing on the list is left out
    entirely - so the table shows the shape of the grind without the empty half."""
    names = load_items()["items"]
    rows = []
    for label, ids in families:
        if not any(counts.get(item_id) for item_id in ids if item_id):
            continue
        rows.append(
            {
                "label": label,
                "cells": [
                    item_id
                    and {
                        "id": item_id,
                        "count": counts.get(item_id, 0),
                        "name": names.get(str(item_id), f"Item {item_id}"),
                    }
                    for item_id in ids
                ],
            }
        )

    return {"kinds": list(kinds), "rows": rows} if rows else None


def _build_families() -> list[tuple[str, tuple[int, int]]]:
    """(row label, (regular id, Z id)) per base material, named after the regular grade."""
    names = load_items()["items"]

    return [
        (names.get(str(regular), f"Item {regular}"), (regular, z))
        for regular, z in zip(CANNON_MATERIALS, CANNON_Z_MATERIALS, strict=True)
    ]


# The cannon comes with the development; the other two are opt-in add-ons.
CANNON_PARTS = (
    ("cannon", gettext_noop("Cannon")),
    ("base", gettext_noop("Foundation")),
    ("deco", gettext_noop("Style")),
)
CANNON_ADDONS = ("base", "deco")


def part_cost(part: Mapping, now: int) -> list[list[int]]:
    """The recipe rows left to take a part from level now to its max; starting from
    level 0 includes the one-time construction stages."""
    rows = part["levels"][now:]
    return part["construction"] + rows if now == 0 and rows else rows


def _spend_rows(
    rows: Iterable[Iterable[int]], item_ids: Iterable[int]
) -> tuple[Counter, int, int, int]:
    """(material counts, build hours, engineers at once, engineers over all levels) over
    the given recipe rows. Engineers aren't spent like a material - a level needs that
    many free at the same time and gets them back - so both figures are worth knowing:
    the peak is the crew you have to own, the sum is how much engineer work is left."""
    spent: Counter = Counter()
    hours = peak = crew = 0
    for time, needed, *counts in rows:
        hours += time
        peak = max(peak, needed)
        crew += needed
        for item_id, item_count in zip(item_ids, counts, strict=True):
            spent[item_id] += item_count

    return +spent, hours, peak, crew


def _cat_card(plan: UnitPlan, evolve: Mapping, talents: Mapping, wanted: dict) -> dict:
    """One cat on the list: every evolution and talent it can be grinding for, which of
    them are picked (``wanted`` maps a talent slot to its target level), and what those
    cost. ``spend`` is the card's item bill, which the board folds into the overview."""
    key = str(plan.unit.unit_id)
    cost = evolve.get(key, {})
    spend: Counter = Counter()
    forms, xp = [], 0
    for checked, form_key, label in (
        (plan.tf, "tf", gettext_noop("True Form")),
        (plan.uf, "uf", gettext_noop("Ultra Form")),
    ):
        form = plannable_form(cost, form_key)
        if form is None:
            continue
        forms.append(
            {
                "key": form_key,
                "label": label,
                "checked": checked,
                "xp": form["xp"],
                "cost": _named_items(dict(form["items"])),
            }
        )
        if checked:
            xp += form["xp"]
            for item_id, count in form["items"]:
                spend[item_id] += count

    slots, np = [], 0
    for index, slot in enumerate(talents["units"].get(key, [])):
        text = talents["texts"].get(str(slot["text"]), "")
        steps = talent_np_steps(slot, talents["curves"])
        level = wanted.get(index, 0)
        level = slot["max"] if level is None else min(level, slot["max"])
        slots.append(
            {
                "index": index,
                "label": talent_label(text),
                "title": " ".join(_TAG_MARKUP.sub(" ", text).split()),
                "max": slot["max"],
                "level": level,
                "np": steps[level],
                "full_np": steps[-1],
                "steps": ",".join(map(str, steps)),
                "ultra": slot["ultra"],
                "checked": level > 0,
            }
        )
        np += steps[level]

    picked = sum(pick["checked"] for pick in forms + slots)
    maxed = all(form["checked"] for form in forms) and all(
        slot["level"] == slot["max"] for slot in slots
    )

    return {
        "unit": plan.unit,
        "forms": forms,
        "slots": slots,
        "talent_groups": [
            (label, group)
            for label, group in (
                (gettext_noop("Talents"), [slot for slot in slots if not slot["ultra"]]),
                (gettext_noop("Ultra Talents"), [slot for slot in slots if slot["ultra"]]),
            )
            if group
        ],
        "cost": _named_items(spend),
        "spend": spend,
        "xp": xp,
        "np": np,
        "picked": picked,
        "offered": len(forms) + len(slots),
        "maxed": maxed,
    }


def _base_card(cannon: Mapping, plan: CannonPlan, material_ids: Mapping) -> dict:
    """One Cat Base development: the cannon plus whichever of its Foundation and Style
    add-ons are switched on, each at the level it sits at now, with what the levels
    still ahead of it cost. A switched-off add-on is listed but costs nothing."""
    spend: Counter = Counter()
    parts, hours, peak, crew = [], 0, 0, 0
    for key, label in CANNON_PARTS:
        part = cannon["parts"].get(key)
        if part is None:
            continue
        addon = key in CANNON_ADDONS
        on = getattr(plan, f"{key}_on") if addon else True
        now = getattr(plan, f"{key}_now")
        top = len(part["levels"])
        cost, time, at_once, over_all = (
            _spend_rows(part_cost(part, now), material_ids[key]) if on else (Counter(), 0, 0, 0)
        )
        spend += cost
        hours += time
        peak = max(peak, at_once)
        crew += over_all
        parts.append(
            {
                "key": key,
                "label": label,
                "addon": addon,
                "on": on,
                "now": now,
                "max": top,
                "left": top - now,
                "levels": range(top + 1),
                "cost": _named_items(cost),
                "time": time,
                "engineers": at_once,
                "engineers_total": over_all,
            }
        )

    return {
        "id": cannon["id"],
        "name": cannon["name"],
        "parts": parts,
        "spend": spend,
        "hours": hours,
        "engineers": peak,
        "engineers_total": crew,
        "cost": _named_items(spend),
        "left": sum(part["left"] for part in parts if part["on"]),
    }


def _plans[M: models.Model](model: type[M], profile: Profile) -> models.QuerySet[M]:
    """The profile's rows of a plan model; a first visit's unsaved profile has none, so
    asking costs no query."""
    rows = model.objects.filter(profile_id=profile.pk)

    return rows if profile.pk else rows.none()


def resources_board(profile: Profile) -> dict:
    """Everything the player's Resources page shows: a card per cat on the list, a card per Cat
    Base development being levelled, and the overview totalling the two. It renders whole
    on every change, so nothing can drift.

    The two grinds stay apart in the overview - catfruit comes off stages, base materials
    off the Ototo, and nothing you farm serves both - so each gets its own table and its
    own counters (XP and NP for the cats, build time and engineers for the base)."""
    evolve = load_evolve()["units"]
    talents = load_talents()
    wanted: dict[int, dict] = {}
    for unit_id, slot, level in _plans(TalentPlan, profile).values_list("unit_id", "slot", "level"):
        wanted.setdefault(unit_id, {})[slot] = level

    evolve_totals: Counter = Counter()
    cats, xp, np = [], 0, 0
    for plan in _plans(UnitPlan, profile).select_related("unit").order_by("unit__name"):
        card = _cat_card(plan, evolve, talents, wanted.get(plan.unit_id, {}))
        evolve_totals += card["spend"]
        xp += card["xp"]
        np += card["np"]
        cats.append(card)

    doc = load_cannons()
    material_ids = {
        "cannon": doc["materials"],
        "base": doc["zmaterials"],
        "deco": doc["zmaterials"],
    }
    plans = {plan.cannon_id: plan for plan in _plans(CannonPlan, profile)}
    build_totals: Counter = Counter()
    base, hours, peak, crew = [], 0, 0, 0
    for cannon in doc["cannons"]:
        plan = plans.get(cannon["id"])
        if plan is None:
            continue
        card = _base_card(cannon, plan, material_ids)
        build_totals += card["spend"]
        hours += card["hours"]
        peak = max(peak, card["engineers"])
        crew += card["engineers_total"]
        base.append(card)

    gridded = {item_id for _, ids in EVOLVE_FAMILIES for item_id in ids if item_id}

    return {
        "cats": cats,
        "base": base,
        # Eight developments is a row of toggles, not a catalogue to search - unlike the
        # cats, whose picker is client-rendered off a shipped-once list.
        "base_picks": [
            {"id": cannon["id"], "name": cannon["name"], "on": cannon["id"] in plans}
            for cannon in doc["cannons"]
        ],
        "planned_cats": ",".join(str(card["unit"].unit_id) for card in cats),
        "evolve_grid": _grid(EVOLVE_FAMILIES, EVOLVE_KINDS, evolve_totals),
        # A material the families above don't place (a new fruit in a fresh tarball)
        # still has to show up somewhere, so it trails the grid as a plain row.
        "evolve_extra": _named_items({k: v for k, v in evolve_totals.items() if k not in gridded}),
        "build_grid": _grid(_build_families(), BUILD_KINDS, build_totals),
        "xp": xp,
        "np": np,
        "hours": hours,
        "engineers": peak,
        "engineers_total": crew,
    }


@catalogue_cached
def cat_options() -> list[dict]:
    """The cat picker's catalogue: every named unit, with its form names so the search
    matches on any of them. ``grind`` is False for a cat with no catfruit evolution or
    talents - the picker still finds it, to say so, rather than leave it missing."""
    evolve = load_evolve()["units"]
    talents = load_talents()["units"]

    return [
        {
            "id": unit_id,
            "name": name,
            "forms": forms,
            "grind": str(unit_id) in talents
            or any(plannable_form(evolve.get(str(unit_id), {}), key) for key in ("tf", "uf")),
        }
        for unit_id, name, forms in Unit.objects.named()
        .order_by("name")
        .values_list("unit_id", "name", "forms")
    ]


def dictionary_sections(
    units: Iterable[Unit], order: Iterable[int]
) -> list[tuple[str, list[Unit]]]:
    """Units binned by rarity in the in-game Cat Guide arrangement: each bin follows
    the guide's order, units the guide doesn't list trailing in id order."""
    position = {unit_id: index for index, unit_id in enumerate(order)}
    unlisted = len(position)
    return [
        (rarity, sorted(bin, key=lambda unit: (position.get(unit.unit_id, unlisted), unit.unit_id)))
        for rarity, bin in _by_rarity(units)
    ]


# A unit carried by more series than this is part of the shared rare/super pool that
# every capsule banner offers, not exclusive to any set.
_REGULAR_SERIES_LIMIT = 3

REGULARS_LABEL = gettext_noop("Rare Capsule Regulars")
ADDONS_LABEL = gettext_noop("Rare Capsule Add-ons")

# True regulars ride along on at least this share of all scheduled series; the rest of
# the shared crowd are add-ons (Grandon Mining Corps, the Neneko gang, Reinforcement,
# the Brainwashed cats) that many banners bolt on but fests and collabs skip.
_REGULAR_CARRY = 0.6

# Ticket gachas by their ItemID_Ticket: their pools mix every set, so no set name fits.
_TICKET_NAMES = {29: gettext_noop("Platinum Capsules"), 145: gettext_noop("Legend Capsules")}

# Display respellings over the Cat Guide's own set names, applied wherever a set name
# becomes a label (collection sections, picker titles).
_SET_DISPLAY = {"UBER FEST": "UBERFEST", "Royalfest": "RoyalFest"}


def _display(set_name: str) -> str:
    return _SET_DISPLAY.get(set_name, set_name)


# The recurring fest capsules by their stable series id (GatyaData_Option_SetR seriesID,
# unchanged across reruns). Their pools mix every set, so neither the Cat Guide nor the
# run's marketing text names them; where the guide DOES name one (UBERFEST, EPICFEST,
# RoyalFest), the label here matches its displayed name so both name the same section.
FEST_SERIES = {
    19: gettext_noop("UBERFEST"),
    27: gettext_noop("EPICFEST"),
    35: gettext_noop("Best of the Best"),
    39: gettext_noop("Neo Best of the Best"),
    42: gettext_noop("SUPERFEST"),
    47: gettext_noop("Dynasty Fest"),
    50: gettext_noop("RoyalFest"),
    59: gettext_noop("Busterfest"),
    70: gettext_noop("Best of the Best: Milestone Editions"),
}
# The fests the Cat Guide also names as a set (by its English name). Each version calls
# such a fest by that set's name in its own data, so the fest's extras merge into the
# set's section there too.
_FEST_GUIDE_SETS = {19: "UBER FEST", 27: "EPICFEST", 50: "Royalfest"}


@cache
def _local_set_names(region: str) -> dict[str, str]:
    """{English Cat Guide set name: the version's own}, matched through the units."""
    if region == DEFAULT_REGION:
        return {}

    local = {record["id"]: record["set"] for record in load_records(region) if record["set"]}
    names: dict[str, str] = {}
    for record in load_records(DEFAULT_REGION):
        if record["set"] and record["id"] in local:
            names.setdefault(record["set"], local[record["id"]])

    return names


def fest_label(sid: int) -> str:
    """A fest's section label in the active version: the Cat Guide set it shares a name
    with, as the version names it, else its English label (translated where shown)."""
    local = _local_set_names(active_region()).get(_FEST_GUIDE_SETS.get(sid, ""))

    return _display(local) if local else FEST_SERIES[sid]


def section_notes() -> dict[str, str]:
    """SECTION_NOTES under the labels the active version's sections carry."""
    return SECTION_NOTES | {
        fest_label(sid): SECTION_NOTES[FEST_SERIES[sid]]
        for sid in _FEST_GUIDE_SETS
        if FEST_SERIES[sid] in SECTION_NOTES
    }


def tier_set_label(entry: Mapping) -> str:
    """A per-set tier list's label in the active version: the Cat Guide set most of its
    ranked units belong to, as the version names it; the tier site's own label otherwise."""
    if active_region() == DEFAULT_REGION:
        return entry["label"]

    sets = {record["id"]: record["set"] for record in load_records() if record["set"]}
    found = Counter(
        sets[unit["unit_id"]]
        for row in entry["tiers"]
        for unit in row["entries"]
        if unit["unit_id"] in sets
    )
    ranked = sum(len(row["entries"]) for row in entry["tiers"])
    if found:
        name, count = found.most_common(1)[0]
        if count * 2 >= ranked:
            return name

    return entry["label"]


# A fest carrying at least this share of a set (or of the standard legends) features it.
_FEST_COVER = 0.6
# A set carried by more fests than this is the general Uber pool every fest drops
# (Uberfest, Epicfest and Superfest all carry the classic sets), not a fest's feature.
_FEST_SET_CAP = 2

# One-line section explainers for the collection's by-set view.
_FEST_NOTE = gettext_noop("Fest exclusives; every standard-set Uber also drops here.")
_BOTB_NOTE = gettext_noop(
    "Anniversary capsules: a rotating best-of selection plus these exclusives."
)
_LEGEND_NOTE = gettext_noop("Boosted Legend Rare rates; every standard Legend drops here.")
SECTION_NOTES = {
    REGULARS_LABEL: gettext_noop(
        "The shared Rare/Super pool; these drop on every Rare Capsule banner."
    ),
    ADDONS_LABEL: gettext_noop(
        "Extra regulars many banners add to the shared pool; fests skip them."
    ),
    "UBERFEST": _FEST_NOTE,
    "EPICFEST": _FEST_NOTE,
    "SUPERFEST": gettext_noop(
        "Uberfest and Epicfest exclusives combined; every standard-set Uber drops too."
    ),
    "Dynasty Fest": gettext_noop("Every seasonal set in one capsule."),
    "Busterfest": gettext_noop("Every Buster unit in one capsule."),
    "RoyalFest": _LEGEND_NOTE,
    "Best of the Best: Milestone Editions": _LEGEND_NOTE,
    "Best of the Best": _BOTB_NOTE,
    "Neo Best of the Best": _BOTB_NOTE,
}


@cache
def _committed_series_pools(region: str) -> tuple[dict, dict]:
    return _walk_series_pools(load_events(), load_pools(), load_series())


def _series_pools(events=None, pools=None, series=None):
    """Each series' latest scheduled run and that run's pool: ({sid: event}, {sid: ids}).

    Left to the committed data it's memoized per region: this sweep over every scheduled
    event backs both the picker's banner titles and the collection's by-set view, and it
    only shifts on a re-import (a fresh process). Read-only downstream."""
    if events is None and pools is None and series is None:
        return _committed_series_pools(active_region())

    return _walk_series_pools(
        events if events is not None else load_events(),
        pools if pools is not None else load_pools(),
        series if series is not None else load_series(),
    )


def _walk_series_pools(events, pools, series):
    latest: dict[int, GachaEventRow] = {}
    for event in events:
        sid = series.get(event.pool_id)
        current = latest.get(sid)
        # A run whose pool hasn't shipped has no cats to speak for its series yet.
        known = sid is not None and event.pool_id in pools
        if known and (current is None or event.start > current.start):
            latest[sid] = event

    members = {sid: set(pools.get(event.pool_id, ())) for sid, event in latest.items()}

    return latest, members


def series_names(units, events=None, pools=None, series=None, tickets=None) -> dict[int, str]:
    """The official display name per series id, e.g. {1: 'The Dynamites'}.

    Each Cat Guide set names its HOME series: the smallest pool that carries most of the
    set's units - the set's own banner, not a fest/Platinum umbrella that also happens to
    have them all. Recurring fests get their FEST_SERIES name, ticket gachas
    (Platinum/Legend Capsules) get their ticket's name; series the game data doesn't name
    (collabs) aren't here, so callers fall back to the run's marketing text."""
    latest, members = _series_pools(events, pools, series)
    tickets = tickets if tickets is not None else load_tickets()

    by_set: dict[str, set[int]] = {}
    for unit in units:
        if unit.set_name:
            by_set.setdefault(unit.set_name, set()).add(unit.unit_id)

    names: dict[int, str] = {}
    # Biggest set first, so it wins if two sets share a home pool.
    for name, ids in sorted(by_set.items(), key=lambda kv: -len(kv[1])):
        carriers = [sid for sid, member in members.items() if len(member & ids) * 2 >= len(ids)]
        if carriers:
            names.setdefault(min(carriers, key=lambda sid: len(members[sid])), _display(name))

    for sid in latest:
        if sid in FEST_SERIES:
            names.setdefault(sid, gettext(fest_label(sid)))

    for sid, event in latest.items():
        ticket = tickets.get(event.pool_id)
        if ticket in _TICKET_NAMES:
            names[sid] = gettext(_TICKET_NAMES[ticket])

    return names


def banner_titles(
    units=None, events=None, pools=None, series=None, tickets=None, official=None
) -> dict[int, str]:
    """{pool_id: display title} for picker rows - the pool's series name where one is
    known, else PONOS's official title for it (collabs, one-off specials); pools with
    neither keep their marketing text as the title."""
    units = units if units is not None else set_units()
    series = series if series is not None else load_series()
    official = official if official is not None else load_titles()
    names = series_names(units, events, pools, series, tickets)

    return {**official, **{pid: names[sid] for pid, sid in series.items() if sid in names}}


def display_titles(events=None) -> dict[str, str]:
    """{run name: short display title} - the picker's set-derived titles rekeyed by the
    banner names the roller uses, so track legends and step headers can lead with 'The
    Dynamites' instead of the run's marketing text. Untitled names are absent (callers
    fall back to the name itself)."""
    events = events if events is not None else load_events()
    titles = banner_titles(events=events)

    return {event.name: titles[event.pool_id] for event in events if event.pool_id in titles}


def _titled(names, titles):
    """The display titles for a banner-name list, deduped (reruns share a title)."""
    return sorted({titles.get(name, name) for name in names})


def set_sections(
    units: Iterable[Unit], events=None, pools=None, series=None
) -> list[tuple[str, list[tuple[str, list[Unit]]]]]:
    """The by-gacha-set view: every gacha unit under its home set(s), split by rarity -
    ``[(set_label, [(rarity, [unit, ...]), ...]), ...]``.

    A unit's home is its official Cat Guide set name (The Dynamites, Iron Legion, ...).
    Units the guide doesn't place fall back to the banner series that carries them -
    reruns share a series id, so a returning set never shows up twice. A series whose
    pool's named members mostly belong to one set (that set's own banner) counts as that
    set, so its unnamed legend joins them; a mixed pool (a fest/Platinum umbrella) never
    claims a home. Whatever's left homes to its smallest carrier's series, labelled by
    the latest run's text. Units in more series than _REGULAR_SERIES_LIMIT are the shared
    pool that leads the page: true regulars (carried almost everywhere) under
    REGULARS_LABEL, the rest - banner add-ons that fests skip - under ADDONS_LABEL. Units
    in no pool (Normal/Special/story cats) are left to the rarity view.

    The recurring fests (FEST_SERIES) get their own sections, and unlike homes they can
    repeat units - it's the same cat everywhere, so its marks stay in sync. A fest lists
    its exclusives (umbrella-only units like Izanagi, on EVERY fest that carries them),
    any set it (almost) fully bundles - Superfest = Uberfest + Epicfest, Dynasty Fest =
    the seasonal sets, Busterfest = the Busters - unless every fest carries that set
    anyway (the classic sets), and the standard legends when it carries nearly all of
    them (the legend-rate fests: Royalfest, the Milestone capsules).

    Order: regulars and add-ons first, then named sets and fests by dictionary order
    (lowest unit id), then series groups, newest run first.
    """
    latest, members = _series_pools(events, pools, series)

    # A series speaks for a set when most of its pool's set-named members agree; a pool
    # naming many sets about equally is an umbrella (fests, Platinum) and claims nobody.
    unit_sets = {unit.unit_id: unit.set_name for unit in units if unit.set_name}
    series_set: dict[int, str] = {}
    umbrella: set[int] = set()
    for sid, ids in members.items():
        counts = Counter(unit_sets[uid] for uid in ids if uid in unit_sets)
        if counts:
            top, hits = counts.most_common(1)[0]
            if hits * 2 > counts.total():
                series_set[sid] = top
            else:
                umbrella.add(sid)

    named: dict[str, dict[int, Unit]] = {}
    homed: dict[int, list[Unit]] = {}
    regulars: list[Unit] = []
    addons: list[Unit] = []
    fests: dict[int, dict[int, Unit]] = {sid: {} for sid in FEST_SERIES if sid in members}
    standard_legends: set[int] = set()
    for unit in units:
        if unit.set_name:
            named.setdefault(_display(unit.set_name), {})[unit.unit_id] = unit
            continue

        candidates = [sid for sid, ids in members.items() if unit.unit_id in ids]
        if not candidates:
            continue

        specific = [sid for sid in candidates if sid not in umbrella]
        if not specific:
            # Fest exclusives have no banner of their own; they live on every fest
            # that carries them (Izanagi on both Uberfest and Superfest).
            carried = [sid for sid in candidates if sid in fests]
            for sid in carried:
                fests[sid][unit.unit_id] = unit

            if not carried:
                addons.append(unit)
            continue

        if unit.rarity == Rarity.LEGEND_RARE.value:
            standard_legends.add(unit.unit_id)

        if len(specific) > _REGULAR_SERIES_LIMIT:
            shared = len(candidates) >= _REGULAR_CARRY * len(members)
            (regulars if shared else addons).append(unit)
            continue

        home = min(specific, key=lambda sid: len(members[sid]))
        if home in series_set:
            named.setdefault(_display(series_set[home]), {})[unit.unit_id] = unit
        else:
            homed.setdefault(home, []).append(unit)

    by_id = {unit.unit_id: unit for unit in units}
    by_set: dict[str, set[int]] = {}
    for uid, name in unit_sets.items():
        by_set.setdefault(name, set()).add(uid)

    for ids in by_set.values():
        carriers = [sid for sid in fests if len(members[sid] & ids) >= _FEST_COVER * len(ids)]
        if 0 < len(carriers) <= _FEST_SET_CAP:
            for sid in carriers:
                for uid in sorted(members[sid] & ids):
                    fests[sid][uid] = by_id[uid]

    if standard_legends:
        for sid in fests:
            hit = members[sid] & standard_legends
            if len(hit) >= _FEST_COVER * len(standard_legends):
                for uid in sorted(hit):
                    fests[sid][uid] = by_id[uid]

    # A fest sharing its label with a Cat Guide set (UBER FEST, EPICFEST, Royalfest) IS
    # that set's banner, so merging by label folds the extras into the named section.
    for sid, extras in fests.items():
        if extras:
            named.setdefault(fest_label(sid), {}).update(extras)

    sections = [
        (label, cats)
        for label, cats in ((REGULARS_LABEL, regulars), (ADDONS_LABEL, addons))
        if cats
    ]
    sections += sorted(
        ((label, list(group.values())) for label, group in named.items()),
        key=lambda kv: (min(u.unit_id for u in kv[1]), kv[0]),
    )
    sections += [
        (latest[sid].name, homed[sid])
        for sid in sorted(homed, key=lambda sid: latest[sid].start, reverse=True)
    ]

    return [(label, _by_rarity(cats)) for label, cats in sections]


def _effective_runs(events) -> list[tuple[GachaEventRow, date, date]]:
    """Schedule runs with overlapping same-name reruns sorted out: a rerun replaces the
    one before it (permanent banners carry a placeholder 2030 end, so the Platinum
    Capsules' April run really ends as the July rerun starts). A run's dates are its
    changeover days - it ends at the daily reset on its last one, when the next begins -
    so a replaced run ends on its successor's start, like every other banner swapped
    that day. Sorted by start; ends are inclusive."""
    by_name: dict[str, list] = {}
    for event in events:
        by_name.setdefault(event.name, []).append(event)

    capped = []
    for runs in by_name.values():
        runs.sort(key=lambda e: e.start)
        for event, successor in zip(runs, runs[1:] + [None], strict=True):
            end = min(event.end, successor.start) if successor else event.end
            capped.append((event, event.start, end))

    return sorted(capped, key=lambda run: run[1])


class Run(NamedTuple):
    """A picker row's date span, inclusive. The ISO pair is what the row's
    data-start/data-end carry (the client compares them lexically), the label what it
    prints; both are worked out here because a locale-aware date filter per row, on
    every one of ~2000 rows, was a fifth of the Past fragment's render."""

    start: date
    end: date

    @property
    def iso_start(self) -> str:
        return self.start.isoformat()

    @property
    def iso_end(self) -> str:
        return self.end.isoformat()

    @property
    def label(self) -> str:
        """The span as the picker prints it: "Since <start>" for a permanent run, both
        years when it crosses New Year ("Dec 29 - Jan 1, 2026" would misread), else
        the year once."""
        if self.end.year >= 2030:
            return gettext("Since %(date)s") % {"date": _day(self.start)}
        if self.start.year != self.end.year:
            start = _day(self.start)
        else:
            start = _day(self.start, year=False)

        return gettext("%(start)s – %(end)s") % {"start": start, "end": _day(self.end)}

    @property
    def short(self) -> str:
        """The span without years, for a live or upcoming run where the year goes without
        saying: "Nov 23 – 27", "Nov 30 – Dec 4", "Since Nov 27"."""
        start = _day(self.start, year=False)
        if self.end.year >= 2030:
            return gettext("Since %(date)s") % {"date": start}
        if (self.start.year, self.start.month) == (self.end.year, self.end.month):
            # Translators: Django date format for the end day of a span within one month,
            # e.g. the "27" of "Nov 23 – 27".
            end = date_format(self.end, gettext("j"))
        else:
            end = _day(self.end, year=False)

        return gettext("%(start)s – %(end)s") % {"start": start, "end": end}


def _day(day: date, year: bool = True) -> str:
    """ "Oct 15, 2026" (or "Oct 15") in English; each language words the date its own way,
    so the format itself is translated (Django date-format characters)."""
    # Translators: Django date format for a day with its year, e.g. "Oct 15, 2026".
    with_year = gettext("M j, Y")
    # Translators: Django date format for a day in the current year, e.g. "Oct 15".
    without_year = gettext("M j")

    return date_format(day, with_year if year else without_year)


class PickerRow(NamedTuple):
    """One banner row of the target picker: the run's name and display title, its dates
    (None for an undated banner), its cats binned by rarity, the units it debuts, what
    sets the run apart (pills), its capsule ticket, the wished-for cats you don't own on
    it, how long until it starts or ends, and its dates without the year it goes
    without saying."""

    name: str
    title: str
    dates: Run | None
    rarities: list
    new: Sequence[str] = ()
    pills: Sequence[tuple[str, str]] = ()
    capsule: str = ""
    wanted: Sequence[str] = ()
    left: str = ""
    ending: bool = False
    span: str = ""
    rates: Sequence[RunRate] = ()
    pool: int | None = None
    first: bool = False


class RunRate(NamedTuple):
    """One rarity's drop rate on a run, for the line an opened banner shows: the rarity,
    the rate as printed ("5%"), and whether it beats a plain rare gacha's."""

    rarity: str
    rate: str
    up: bool


# A rare gacha's usual odds, in basis points: what a run's rates line compares against.
_USUAL_RATES = {
    Rarity.RARE: 7000,
    Rarity.SUPER_RARE: 2500,
    Rarity.UBER_SUPER_RARE: 500,
    Rarity.LEGEND_RARE: 30,
}
# The schedule's stand-in end for a banner with no announced end.
_OPEN_ENDED = date(2030, 1, 1)


def run_pills(event: GachaEventRow) -> list[tuple[str, str]]:
    """What sets a run's multi apart, as (kind, label) pairs: guaranteed or step-up."""
    pills = []
    if event.guaranteed:
        pills.append(("guaranteed", gettext("Guaranteed")))
    if event.step_up:
        pills.append(("step-up", gettext("Step-up")))

    return pills


def run_rates(event: GachaEventRow) -> list[RunRate]:
    """A run's drop rate per rarity, each flagged when it beats a plain rare gacha's - an
    Uber or Legend boost - so the line can light just what's special."""
    rates = {
        Rarity.RARE: event.rare,
        Rarity.SUPER_RARE: event.supa,
        Rarity.UBER_SUPER_RARE: event.uber,
        Rarity.LEGEND_RARE: event.legend,
    }
    boosted = (Rarity.UBER_SUPER_RARE, Rarity.LEGEND_RARE)

    return [
        RunRate(str(rarity), f"{rate / 100:g}%", rarity in boosted and rate > _USUAL_RATES[rarity])
        for rarity, rate in rates.items()
    ]


def wishlist_runs(now: Sequence[PickerRow], upcoming: Sequence[PickerRow]) -> list:
    """Each wished-for cat you don't own that a live or announced run can drop, as (name,
    [(row, live)]): one run per banner, its soonest, live ones first; cats in order of
    their first run."""

    def soonest(run):
        row, live = run
        return not live, row.dates.start

    runs: dict[str, dict[str, tuple]] = {}
    for live, rows in ((True, now), (False, upcoming)):
        for row in rows:
            for name in row.wanted:
                by_title = runs.setdefault(name, {})
                if row.title not in by_title or soonest((row, live)) < soonest(by_title[row.title]):
                    by_title[row.title] = (row, live)

    found = {name: sorted(by_title.values(), key=soonest) for name, by_title in runs.items()}
    return sorted(found.items(), key=lambda item: (*soonest(item[1][0]), item[0]))


def announced_through(events=None) -> str:
    """The last day the announced banners run to, as the footer prints it ("Dec 28, 2026");
    the permanent capsules' placeholder end doesn't count."""
    events = events if events is not None else load_events()
    ends = [e.end for e in events if e.end < _OPEN_ENDED]

    return _day(max(ends)) if ends else ""


def time_left(start: date, end: date, today: date) -> str:
    """How long until a run starts, or until a live one ends; '' once it's over or when it
    has no real end."""
    if start > today:
        # Translators: a banner's days until it starts, short ("in 3d").
        return gettext("in %(n)dd") % {"n": (start - today).days}
    if end < today or end >= _OPEN_ENDED:
        return ""

    days = (end - today).days
    if days == 0:
        return gettext("last day")
    # Translators: a live banner's days until it ends, short ("3d left").
    return gettext("%(n)dd left") % {"n": days}


def _future_number(name: str) -> str:
    """The number in a future uber's label ("Future Uber 3 @ ..." -> "3")."""
    return future_uber_label(name).removeprefix("Future Uber ")


@catalogue_cached
def picker_cats() -> list[Cat]:
    """Every cat with its unit joined, as the target picker lists them."""
    return list(Cat.objects.select_related("unit"))


@catalogue_cached
def guide_units() -> list[Unit]:
    """The named units this region's Cat Guide lists, as the collection shows them."""
    return list(Unit.objects.named().in_guide())


@catalogue_cached
def set_units() -> list[Unit]:
    """The units that belong to a Cat Guide set."""
    return list(Unit.objects.exclude(set_name=""))


@catalogue_cached
def unit_form_names() -> dict[int, list[str]]:
    """{unit_id: its form names} for every catalogued unit."""
    return dict(Unit.objects.values_list("unit_id", "forms"))


@catalogue_cached
def units_by_name() -> dict[str, tuple[int, list[str]]]:
    """{unit name: (unit_id, form names)} for every catalogued unit."""
    return {
        name: (uid, forms)
        for name, uid, forms in Unit.objects.values_list("name", "unit_id", "forms")
    }


@catalogue_cached
def banners_by_name() -> dict[str, Banner]:
    """Every banner, by name."""
    return {banner.name: banner for banner in Banner.objects.all()}


@catalogue_cached
def cat_banner_names() -> dict[int, list[str]]:
    """{cat pk: its banners' names}, read straight off the membership table.

    picker_groups only ever needs the names, and hydrating the m2m the ordinary way turns
    every one of the ~20k pairings into a Banner instance (dates parsed and all), which cost
    more than the whole rest of the picker put together."""
    region = active_region()
    links = Cat.banners.through.objects.filter(cat__region=region, banner__region=region)
    titles = dict(Banner.objects.values_list("pk", "name"))
    names: dict[int, list[str]] = {}
    for cat_id, banner_id in links.values_list("cat_id", "banner_id"):
        names.setdefault(cat_id, []).append(titles[banner_id])

    return names


class CarrierSet(NamedTuple):
    """A set (every run under one title) that drops the searched cat: where it stands -
    "live", "upcoming" or "past" - the run that says so, and its runs as picker rows,
    newest first, the set's first run to carry the cat marked."""

    title: str
    status: str
    lead: Run
    runs: list[PickerRow]


def pool_rarities(pool_id: int, cats: Iterable[Cat], pools=None) -> list:
    """One run's own cats, binned by rarity like a picker row - straight from its pool, so
    an old rerun shows what it really dropped rather than its name's newest lineup."""
    pools = pools if pools is not None else load_pools()
    by_uid = {cat.unit.unit_id: cat for cat in cats if cat.unit is not None}

    return _by_rarity(
        [by_uid[uid] for uid in pools.get(pool_id, ()) if uid in by_uid], reverse=True
    )


def cat_carriers(
    unit_ids: Iterable[int], today: date | None = None, events=None, pools=None
) -> list[tuple[int, str, list[CarrierSet]]]:
    """The banners each of these units drops on, as ``[(unit id, cat name, [CarrierSet,
    ...])]``:
    per run, from that run's own pool, grouped by set title - live sets first, then
    upcoming by their next start, then past by their latest run. Units no pool carries
    are left out."""
    today = today or date.today()
    events = events if events is not None else load_events()
    pools = pools if pools is not None else load_pools()
    forms = unit_form_names()
    pooled = {uid for pool in pools.values() for uid in pool}
    matched = [(uid, forms[uid][0]) for uid in unit_ids if uid in pooled and forms.get(uid)]
    if not matched:
        return []

    titles = banner_titles(events=events)
    runs = _effective_runs(events)
    carriers = []
    for uid, name in matched:
        by_title: dict[str, list] = {}
        for event, start, end in runs:
            if uid in pools.get(event.pool_id, ()):
                title = titles.get(event.pool_id) or event.name
                by_title.setdefault(title, []).append((event, Run(start, end)))

        sets = []
        for title, carried in by_title.items():
            carried.sort(key=lambda run: run[1].start)
            first = carried[0][0]
            live = [dates for _e, dates in carried if dates.start <= today <= dates.end]
            upcoming = [dates for _e, dates in carried if dates.start > today]
            if live:
                status, lead = "live", live[0]
            elif upcoming:
                status, lead = "upcoming", upcoming[0]
            else:
                status, lead = "past", carried[-1][1]

            listed = [
                PickerRow(
                    e.name,
                    title,
                    dates,
                    [],
                    pills=run_pills(e),
                    capsule=banner_currencies([e.name]).get(e.name, ""),
                    left=time_left(dates.start, dates.end, today),
                    ending=dates.start <= today and (dates.end - today).days <= 1,
                    span=dates.short if dates.end >= today else "",
                    rates=run_rates(e),
                    pool=e.pool_id,
                    first=e is first,
                )
                for e, dates in reversed(carried)
            ]
            sets.append(CarrierSet(title, status, lead, listed))

        order = {"live": 0, "upcoming": 1, "past": 2}
        sets.sort(
            key=lambda s: (
                order[s.status],
                s.lead.start.toordinal() * (-1 if s.status == "past" else 1),
            )
        )
        carriers.append((uid, name, sets))

    return carriers


# The rarities only some banners drop: what a banner's wishlist star calls out.
_BANNER_RARITIES = {Rarity.UBER_SUPER_RARE, Rarity.LEGEND_RARE}


def picker_groups(
    cats: Iterable[Cat],
    today: date | None = None,
    events=None,
    titles: Mapping[int, str] = (),
    banner_names: Mapping[int, list[str]] | None = None,
    debuts: Mapping[str, list[str]] | None = None,
    pools: Mapping[int, list[int]] | None = None,
) -> list:
    """The target picker's banner sections, one row per SCHEDULED RUN, like godfat: every
    rerun of every gacha, past and future. A recurring name (Platinum/Legend Capsules,
    reruns) gets its own row per run, each with its own dates, so picking one names an
    exact session. Live and upcoming rows carry their cats, matched by banner name from
    the roll-derived catalogue; past rows carry none - each loads its own pool's cats when
    opened - so the ~2000 old rows stay light.

    ``titles`` maps a run's pool id to its set's display name (banner_titles); rows
    without one fall back to the run's marketing text. ``banner_names`` (cat_banner_names)
    supplies each cat's banner names; left out, they're looked up in one go. ``debuts``
    (live_run_debuts) names the units each run brings to the game for the first time,
    called out on every run's row, past ones included. ``pools`` (the committed gacha
    pools) decide which wished-for cats each run can drop. Returns
    ``[(label, [PickerRow, ...])]``."""
    today = today or date.today()

    if events is None:
        events = load_events()
    if pools is None:
        pools = load_pools()

    titles = titles or {}
    debuts = debuts or {}
    cats = list(cats)
    if banner_names is None:
        banner_names = cat_banner_names() if cats else {}

    by_name: dict[str, list[Cat]] = {}
    other: list[Cat] = []
    for cat in cats:
        names = banner_names.get(cat.pk, ())
        for name in names:
            by_name.setdefault(name, []).append(cat)

        if not names:
            other.append(cat)

    def row(name, dates, title="", with_cats=True, new=()):
        cats_here = _by_rarity(by_name.get(name, []), reverse=True) if with_cats else []
        return PickerRow(name, title or name, dates, cats_here, new)

    # Rares and super rares drop from nearly every banner, so only the ubers name a banner
    # worth calling out.
    wished = {
        name: [
            cat
            for cat in cats_here
            if getattr(cat, "wanted", False)
            and not getattr(cat, "owned", False)
            and cat.rarity in _BANNER_RARITIES
            and cat.unit is not None
        ]
        for name, cats_here in by_name.items()
    }

    def wanted_on(event):
        # The run's own pool, not the banner name's cats: reruns share a name, and a
        # later run's new cat can't drop on this one.
        cats_here = wished.get(event.name)
        if not cats_here:
            return []
        pool = set(pools.get(event.pool_id, ()))
        return sorted(cat.name for cat in cats_here if cat.unit.unit_id in pool)

    def run_row(event, start, end, with_cats=True):
        new = debuts.get(event.event_id, ())
        base = row(event.name, Run(start, end), titles.get(event.pool_id, ""), with_cats, new)
        base = base._replace(rates=run_rates(event), pool=event.pool_id, wanted=wanted_on(event))
        if end < today:
            return base

        return base._replace(
            pills=run_pills(event),
            capsule=banner_currencies([event.name]).get(event.name, ""),
            left=time_left(start, end, today),
            span=Run(start, end).short,
            ending=start <= today and (end - today).days <= 1,
        )

    runs = _effective_runs(events)
    now = [run_row(e, start, end) for e, start, end in runs if start <= today <= end]
    upcoming = [run_row(e, start, end) for e, start, end in runs if start > today]
    past_runs = sorted(
        (run for run in runs if run[2] < today), key=lambda run: run[1], reverse=True
    )

    # A past run's cats come from its own pool when its row is opened (picker_pool), so the
    # ~2000 rows ship without chips.
    past = [run_row(event, start, end, with_cats=False) for event, start, end in past_runs]

    # DB-dated banners the schedule doesn't know (old godfat-era names) still get a row.
    scheduled = {event.name for event, _start, _end in runs}
    banners = {name: banner for name, banner in banners_by_name().items() if name in by_name}
    past += [
        row(name, Run(banner.start, banner.end))
        for name, banner in banners.items()
        if name not in scheduled and banner.end and banner.end < today
    ]
    past.sort(key=lambda r: r[2][0], reverse=True)
    dated = scheduled | {name for name, banner in banners.items() if banner.end}
    leftovers = [row(name, None) for name in sorted(by_name) if name not in dated]
    if other:
        leftovers.append(
            PickerRow("Other", gettext("Other"), None, _by_rarity(other, reverse=True))
        )

    groups = [
        (gettext_noop("Available now"), now),
        (gettext_noop("Upcoming"), upcoming),
        (gettext_noop("Past"), past),
        (gettext_noop("Other"), leftovers),
    ]

    return [group for group in groups if group[1]]


def equivalent_banners(banners: Mapping[str, BannerRolls]) -> dict[str, list[str]]:
    """Map each banner to every banner (itself included) with the exact same roll
    sequence. Same seed + same pool = same pulls, so those banners are swappable for any
    plan rolled on them."""
    groups: dict[tuple, list[str]] = {}
    for name, rolls in banners.items():
        key = (tuple(rolls.pulls), tuple(rolls.guaranteed))
        groups.setdefault(key, []).append(name)

    return {name: names for names in groups.values() for name in names}


def engine_request(op: str, seed: int, prepared: Mapping, count: int, last_cat: str = "") -> dict:
    """A request for the page's engine (neko.wasm): the selected banners (``prepared``,
    roller.prepare_selected) as rates, pools of ids into one name table (so the engine
    compares cats as integers and every name crosses once), multis and capsule currency."""
    names: dict[str, int] = {}

    def ids(pool):
        return [names.setdefault(cat, len(names)) for cat in pool]

    currencies = banner_currencies(prepared)
    banners = [
        {
            "key": key,
            "rates": [run.banner.rates.get(rarity, 0) for rarity in GACHA_RARITIES[:3]],
            "pools": [ids(run.banner.pool(rarity)) for rarity in GACHA_RARITIES],
            "guaranteed_rolls": run.guaranteed_rolls,
            "multis": [[m.rolls, m.cost, m.guaranteed] for m in run.multis or ()],
            "currency": currencies.get(key, ""),
        }
        for key, run in prepared.items()
    ]

    return {
        "op": op,
        "names": list(names),
        "seed": seed,
        "count": count,
        "last_cat": last_cat,
        "banners": banners,
        "text": engine_text(),
    }


class _NameTable:
    """An engine request's name table, growing as other cats get named."""

    def __init__(self, names: list[str]):
        self.names = names
        self.index = {name: i for i, name in enumerate(names)}

    def ids(self, cats) -> list[int]:
        for cat in cats:
            if cat not in self.index:
                self.index[cat] = len(self.names)
                self.names.append(cat)
        return [self.index[cat] for cat in cats]

    def marks(self, view, owned, wanted, unit_ids, tiers) -> dict:
        """``view`` completed with what every rendered cat carries - its ✓ / ★ marks, unit id
        and tier badge - once no more names are coming. Only names in the table can show,
        so the rest of the collection stays home."""
        view["owned"] = [self.index[cat] for cat in owned if cat in self.index]
        view["wanted"] = [self.index[cat] for cat in wanted if cat in self.index]
        view["uids"] = [unit_ids.get(cat) for cat in self.names]
        view["tiers"] = [tiers.get(unit_ids.get(cat)) for cat in self.names]
        return view


def tracks_request(
    seed: int,
    prepared: Mapping,
    count: int,
    last_cat: str = "",
    *,
    rows: int,
    owned: set[str],
    wanted: set[str],
    unit_ids: Mapping[str, int],
    tiers: Mapping[int, dict],
    titles: Mapping[str, str],
    debuts: Mapping[str, set[str]],
    future: Mapping[str, int],
    targets: Mapping[str, str],
    wishlist: Mapping[str, str],
    pks: Mapping[str, int],
    include_guaranteed: bool = True,
    trace: tuple | None = None,
) -> dict:
    """The browse view's Rolls table as an engine request: engine_request plus what
    build_tracks and find_cats take beyond the rolls (the tracks view's inputs), every
    cat an id into the shared name table and every per-banner value in banner order."""
    request = engine_request("tracks", seed, prepared, count, last_cat)
    table = _NameTable(request["names"])
    ids = table.ids
    keys = list(prepared)
    pool = frozenset().union(*(run.pool for run in prepared.values())) if prepared else None
    view = {
        "rows": rows,
        "targets": [[i, rarity] for i, rarity in zip(ids(targets), targets.values(), strict=True)],
        "wishlist": [
            [i, rarity] for i, rarity in zip(ids(wishlist), wishlist.values(), strict=True)
        ],
        "pks": [[i, pk] for i, pk in zip(ids(pks), pks.values(), strict=True)],
        "debuts": [ids(sorted(debuts.get(key, ()))) for key in keys],
        "pool": None if pool is None else ids(sorted(pool)),
        "titles": [titles.get(key, key) for key in keys],
        "future": [future.get(key, 0) for key in keys],
        "include_guaranteed": include_guaranteed,
        "horizon": MAX_TRACK_LENGTH,
        "selected_titles": ", ".join(sorted({titles.get(key, key) for key in keys})),
        "trace": None,
    }
    if trace is not None:
        tag, idx, guaranteed, reroll = trace
        view["trace"] = {"tag": tag, "idx": idx, "guaranteed": guaranteed, "reroll": reroll}
    request["view"] = table.marks(view, owned, wanted, unit_ids, tiers)

    return request


def plan_request(
    op: str,
    seed: int,
    prepared: Mapping,
    count: int,
    last_cat: str = "",
    *,
    targets: set[str],
    tickets: int,
    catfood: int,
    platinum: int,
    legend: int,
    ticket_value: int,
    owned: set[str],
    wanted: set[str],
    unit_ids: Mapping[str, int],
    tiers: Mapping[int, dict],
    titles: Mapping[str, str],
    debuts: Mapping[str, set[str]],
    apply_url: str,
    row_url: str,
    detail: int | None = None,
    subset: set[str] = frozenset(),
) -> dict:
    """A plan search as an engine request: ``op`` "solutions" is find_plan's accordion
    (subset_solutions, ``detail`` rows with their tracks), "plan_row" one opened row's body
    (subset_plan for ``subset``); the budget, the scoped targets and what the rendered
    tracks show, as subset_solutions takes them."""
    request = engine_request(op, seed, prepared, count, last_cat)
    table = _NameTable(request["names"])
    keys = list(prepared)
    request["plan"] = {
        "targets": table.ids(sorted(targets)),
        "tickets": tickets,
        "catfood": catfood,
        "platinum": platinum,
        "legend": legend,
        "ticket_value": ticket_value,
        "detail": detail,
        "subset": table.ids(sorted(subset)),
        "apply_url": apply_url,
        "row_url": row_url,
    }
    view = {
        "titles": [titles.get(key, key) for key in keys],
        "debuts": [table.ids(sorted(debuts.get(key, ()))) for key in keys],
    }
    request["view"] = table.marks(view, owned, wanted, unit_ids, tiers)

    return request


TRACK_ROW_CAP = 100  # A/B rows rendered by default, before a plan extends the window

# Only Uber/Legend cats are worth flagging as "not yet in your collection" in the grid.
_VALUABLE_RARITIES = {Rarity.UBER_SUPER_RARE.value, Rarity.LEGEND_RARE.value}


_MULTI_KIND = re.compile(r"(\d+)-roll( \(guaranteed\))?")


def _kind_label(kind: str) -> str:
    """A plan step's kind ("Single pull", "11-roll (guaranteed)") in the interface language."""
    multi = _MULTI_KIND.fullmatch(kind)
    if multi is None:
        return gettext(kind)

    message = "%(n)s-roll (guaranteed)" if multi.group(2) else "%(n)s-roll"
    return gettext(message) % {"n": multi.group(1)}


def cost_label(tickets, catfood, platinum=0, legend=0):
    """Spell out a plan's price across every currency; pulls are ticket-funded first, and
    Platinum/Legend Capsules spend their own scarce tickets, so a plan can be any mix of
    rare tickets, platinum tickets, legend tickets and catfood."""
    parts = []

    if tickets:
        parts.append(ngettext("%(n)s ticket", "%(n)s tickets", tickets) % {"n": tickets})
    if platinum:
        parts.append(
            ngettext("%(n)s platinum ticket", "%(n)s platinum tickets", platinum) % {"n": platinum}
        )
    if legend:
        parts.append(
            ngettext("%(n)s legend ticket", "%(n)s legend tickets", legend) % {"n": legend}
        )
    if catfood:
        parts.append(gettext("%(n)s catfood") % {"n": catfood})

    return " + ".join(parts) or gettext("free")


def _collection_marks(cat, rarity, owned, wanted, debuts=()):
    """The collection marks every rendered cat carries: ✓ owned, ★ wishlisted, a green
    "new" name for an Uber/Legend not yet in the collection, and a "debut" flag for an uber
    making its first-ever appearance on an upcoming banner (``debuts``). A future-uber
    placeholder is by definition uncollected and new to the banner, so it's green and
    "new"-pilled; ``future`` renders it as plain text (not a real unit - no popup)."""
    if is_future_uber(cat):
        return {"new": True, "owned": False, "wanted": False, "debut": True, "future": True}

    return {
        "new": rarity in _VALUABLE_RARITIES and cat not in owned,
        "owned": cat in owned,
        "wanted": cat in wanted,
        "debut": cat in debuts,
        "future": False,
    }


# Track-cell rarity chips: short labels so a cell's line never wraps (the guide and
# picker keep the full names; data-rarity still carries the full value for colour).
_SHORT_RARITY = {
    str(Rarity.RARE): "Rare",
    str(Rarity.SUPER_RARE): "Super",
    str(Rarity.UBER_SUPER_RARE): "Uber",
    str(Rarity.LEGEND_RARE): "Legend",
}


def _dupe_branch(outcome, obtained, target_names=()):
    """A cell's "if dupe" line: the reroll you get when a dupe lands here, where it jumps
    to, and the seed just after it (its own dice). ``obtained`` - the cat the plan pulled
    at this cell, if lit - puts the gold target pill on this branch when it collected it;
    ``target_names`` (the browse view's searched cats) gilds the branch when its reroll is
    one of them, so a target glows wherever it lands, plan or not."""
    return {
        "cat": outcome.cat,
        "to": _pos_label(outcome.next_position),
        "left": outcome.next_position % 2 == 0,
        "seed": outcome.seed,
        "target": obtained == outcome.cat or outcome.cat in target_names,
    }


@dataclass(slots=True)
class TrackMarks:
    """Where a plan lights up the track, each keyed by its representative banner: the lit
    stream indices (``path``), the cat you get at each lit index (``targets`` - the gold
    pill follows the branch actually pulled), the indices another banner can do
    instead (``shared``, plan_shared), and where the seed lands AFTER the last draw
    (``nexts`` - striped, godfat's next-position marker: the first cat you'd get if you
    kept rolling); ``g*`` twins mark the guaranteed columns. Defaults give an
    unhighlighted track (the browse view)."""

    path: dict[str, set[int]] = field(default_factory=dict)
    targets: dict[str, dict[int, str]] = field(default_factory=dict)
    gpath: dict[str, set[int]] = field(default_factory=dict)
    gtargets: dict[str, dict[int, str]] = field(default_factory=dict)
    shared: dict[str, set[int]] = field(default_factory=dict)
    gshared: dict[str, set[int]] = field(default_factory=dict)
    nexts: dict[str, set[int]] = field(default_factory=dict)
    # Guaranteed cells where the pill sits on the "if dupe" branch (a reroll trace): the
    # clean and dupe columns can award the SAME uber, so a name match can't tell them apart.
    galt_targets: dict[str, set[int]] = field(default_factory=dict)
    # Which plan step (1-based leg number) each lit cell belongs to, so the track can
    # be walked step by step alongside the step list; ``gsteps`` twins the guaranteed
    # columns. Empty on the browse view.
    steps: dict[str, dict[int, int]] = field(default_factory=dict)
    gsteps: dict[str, dict[int, int]] = field(default_factory=dict)


def _representative(name, equivalents):
    """The single banner an equivalent group is rendered under (its first name)."""
    return sorted(equivalents.get(name, [name]))[0]


def _banner_groups(banner_pulls, rerolls, equivalents, guaranteed=None, guaranteed_rerolls=None):
    """Distinct selected banners (equivalent ones merged), each tagged 1, 2, 3...
    with its stream grid, outcome graph and guaranteed-uber grids (clean, plus the
    ``guaranteed_rerolls`` column for a start whose first roll comes up as a dupe)."""
    guaranteed = guaranteed or {}
    guaranteed_rerolls = guaranteed_rerolls or {}
    groups = []
    seen = set()

    for name, pulls in banner_pulls.items():
        names = sorted(equivalents.get(name, [name]))
        rep = names[0]
        if rep in seen:
            continue

        seen.add(rep)
        grid = {stream_index(p.position, p.track): p for p in pulls}
        graph = BannerGraph(rep, pulls, rerolls=rerolls.get(name, ()))
        groups.append(
            {
                "tag": str(len(groups) + 1),
                "names": names,
                "rep": rep,
                "grid": grid,
                "graph": graph,
                "guaranteed": {
                    stream_index(p.position, p.track): p for p in guaranteed.get(name, ())
                },
                "guaranteed_rerolls": {
                    stream_index(p.position, p.track): p for p in guaranteed_rerolls.get(name, ())
                },
            }
        )

    return groups


def build_tracks(
    banner_pulls,
    rerolls,
    equivalents,
    marks=None,
    owned=None,
    guaranteed=None,
    wanted=None,
    titles=None,
    rows=TRACK_ROW_CAP,
    debuts=None,
    future=None,
    unit_ids=None,
    tiers=None,
    currencies=None,
    target_names=None,
    guaranteed_rerolls=None,
):
    """One merged A/B table over every selected banner: each cell stacks each banner's
    cat at that shared stream position (like ubercarry), with rare-dupe switch arrows
    and the plan's path highlighted. Returns ``{"legend": [...], "rows": [...]}``.

    ``marks`` (TrackMarks) is the plan's highlighting; leave it out for the browse view.
    ``owned``/``wanted`` are the cat names you already have / wishlisted, shown with the
    same ✓ / ★ marks the picker uses (``new`` flags Uber/Legend cats missing from your
    collection). ``guaranteed`` maps a banner to its guaranteed-uber column (godfat's:
    the uber a guaranteed multi gives you when STARTED on that cell); banners without a
    guaranteed multi have none, and when no selected banner has any, the columns are left
    out entirely (``has_guaranteed``). ``guaranteed_rerolls`` is the twin column for a
    start whose first roll comes up as a dupe: it puts an "if dupe" line under a guaranteed
    cell (the uber the rerolled multi ends on), shown wherever the normal cell shows one.
    ``titles`` (display_titles) shortens the legend's
    banner names. ``rows`` is how many A/B rows to render (the browse view passes the
    user's "rolls to show"); a plan always extends past it to reach its furthest lit cell.
    ``future`` ({banner name: future-uber count}, browse view only) puts a per-banner
    stepper in the legend, pre-filled with the counts the rolls were padded with; leave
    it out (plan tracks) and no steppers render. ``unit_ids`` ({cat name: unit_id}) tags
    each cell with its catalogue id so the Rolls display-mode toggle can hotlink a form
    icon; names with no catalogued unit (or an empty map) just fall back to text.
    ``tiers`` ({unit_id: badge}, tier_badges) tags each cell with its tier-list placement
    so the track shows the same rank chip the picker does; uncatalogued or unranked cats
    carry none.

    ``target_names`` (the browse view's searched cats: picks, wishlist, toggled future
    ubers) gilds every cell holding one of them - the gold "you picked this" pill the
    legend promises - so a target glows across all its positions before any plan is run.
    A plan passes its own highlighting via ``marks`` and leaves this empty.
    """
    marks = marks or TrackMarks()
    owned = owned or set()
    wanted = wanted or set()
    titles = titles or {}
    debuts = debuts or {}
    unit_ids = unit_ids or {}
    tiers = tiers or {}
    currencies = currencies or {}
    target_names = target_names or set()
    groups = _banner_groups(banner_pulls, rerolls, equivalents, guaranteed, guaranteed_rerolls)
    # "New to this banner" is per banner (newly_added_ubers keys by name); a group merges
    # equivalent banners, so its debut set is the union over the names it stands for.
    for group in groups:
        group["debuts"] = set().union(*(debuts.get(name, set()) for name in group["names"]))

    avail = max((max(g["grid"]) for g in groups if g["grid"]), default=-1) // 2 + 1
    lit = [
        index
        for indices in (*marks.path.values(), *marks.gpath.values(), *marks.nexts.values())
        for index in indices
    ]
    needed = max((index // 2 + 1 for index in lit), default=0)
    max_pos = max(min(avail, max(rows, needed)), 0)

    def entries(index):
        cells = []
        for group in groups:
            tp = group["grid"].get(index)
            if tp is None:
                continue

            graph = group["graph"]
            outcome = graph.outcome(index)
            switched = bool(outcome and outcome.switched)
            rarity = str(tp.rarity)
            on_path = index in marks.path.get(group["rep"], ())

            # Every cell shows the clean roll first: the cat you get if you arrive
            # cleanly. Its dupe branch - a rare that repeats the previous pull rerolls
            # and jumps tracks - shows underneath as one "if dupe" line, whether the
            # straight chain takes it (a static dupe, `switch`), only a bounce path does
            # (godfat's extra R cells), or the remembered last pull dupes the first cell.
            branch = None
            if switched:
                branch = outcome
            elif graph.realized(index):
                reroll = graph.reroll(index)
                if reroll is not None and reroll.cat:
                    branch = reroll

            # The cat the plan got here, if lit: the gold pill follows the branch the
            # plan actually pulls (a dupe-collected target lights the "if dupe" name,
            # not the clean one). On the browse view (no plan), a searched cat gilds its
            # clean cell too, so a target glows wherever it turns up.
            obtained = marks.targets.get(group["rep"], {}).get(index)
            cell_marks = _collection_marks(tp.cat, rarity, owned, wanted, group["debuts"])
            alt = _dupe_branch(branch, obtained, target_names) if branch is not None else None
            target = obtained == tp.cat or tp.cat in target_names
            entry = {
                "tag": group["tag"],
                "idx": index,
                "cat": tp.cat,
                "uid": unit_ids.get(tp.cat),
                "tier": tiers.get(unit_ids.get(tp.cat)),
                "rarity": rarity,
                "rarity_label": _SHORT_RARITY.get(rarity, rarity),
                "switch": switched,
                "alt": alt,
                "on_path": on_path,
                "step": marks.steps.get(group["rep"], {}).get(index),
                "target": target,
                # The cell reads as a target when either branch is one. Worked out here so
                # the template never has to probe a branch that isn't there.
                "lit": target or bool(alt and alt["target"]),
                "shared": not on_path and index in marks.shared.get(group["rep"], ()),
                "next": index in marks.nexts.get(group["rep"], ()),
                # The line's own dice: the RNG state just after this clean pull (the dupe
                # branch's different state rides on the branch dice).
                "seed": tp.seed,
                **cell_marks,
            }
            # A future-uber cell shows the short "Future Uber n" (the column already names the
            # banner); real cells display ``cat`` as-is, so they carry no separate label.
            if cell_marks["future"]:
                entry["future_n"] = _future_number(tp.cat)
            cells.append(entry)

        return cells

    def cell_details(index):
        # The cell's raw RNG values for the details view (godfat's seed column): the
        # rarity seed the roll started from (the rarity band is read off it) and the slot
        # seed that indexes the pool. Both are stream values, the same for every banner
        # rolled here, so read them off any stacked pull.
        for group in groups:
            tp = group["grid"].get(index)
            if tp is not None:
                return {"rarity_seed": tp.rarity_seed, "slot_seed": tp.seed}

        return None

    def guaranteed_entries(index):
        cells = []
        for group in groups:
            tp = group["guaranteed"].get(index)
            if tp is None or not tp.cat:  # no guarantee on this banner, or an empty uber pool
                continue

            rarity = str(tp.rarity)
            on_path = index in marks.gpath.get(group["rep"], ())
            cell_marks = _collection_marks(tp.cat, rarity, owned, wanted, group["debuts"])
            # The clean and dupe guaranteed columns can award the SAME uber, so the pill
            # placement can't ride on a name match alone: galt_targets says a reroll trace
            # picked the "if dupe" line, pinning the pill there and off the clean one.
            gobtained = marks.gtargets.get(group["rep"], {}).get(index)
            gpicked_alt = index in marks.galt_targets.get(group["rep"], ())
            target = (gobtained == tp.cat and not gpicked_alt) or tp.cat in target_names
            entry = {
                "tag": group["tag"],
                "idx": index,
                "cat": tp.cat,
                "uid": unit_ids.get(tp.cat),
                "tier": tiers.get(unit_ids.get(tp.cat)),
                "rarity": rarity,
                "rarity_label": _SHORT_RARITY.get(rarity, rarity),
                # The state after the multi's final (guaranteed) draw - "as if you
                # rolled this multi": what its dice jumps to. Rolling TO the multi
                # is the track cell's own dice (same start anchor).
                "seed": tp.seed,
                "on_path": on_path,
                "step": marks.gsteps.get(group["rep"], {}).get(index),
                "target": target,
                "lit": target,
                "alt": None,
                "shared": not on_path and index in marks.gshared.get(group["rep"], ()),
                **cell_marks,
            }
            if cell_marks["future"]:
                entry["future_n"] = _future_number(tp.cat)

            # The guaranteed column's "if dupe" line: when this cell (the multi's first
            # roll) arrives as a dupe, the reroll jumps the chain, so the multi ends on a
            # different cell and can hand you a different uber (godfat's guaranteed R cell).
            # Shown under exactly the condition the normal cell shows its own dupe line, so
            # the two "if dupe" rows line up across the A/B and guaranteed columns.
            graph = group["graph"]
            outcome = graph.outcome(index)
            if (outcome and outcome.switched) or graph.realized(index):
                dupe = group["guaranteed_rerolls"].get(index)
                if dupe is not None and dupe.cat:
                    dupe_marks = _collection_marks(
                        dupe.cat, str(dupe.rarity), owned, wanted, group["debuts"]
                    )
                    alt = {
                        "cat": dupe.cat,
                        "seed": dupe.seed,
                        "guaranteed": True,
                        "future": dupe_marks["future"],
                        "target": (gobtained == dupe.cat and (gpicked_alt or gobtained != tp.cat))
                        or dupe.cat in target_names,
                    }
                    if dupe_marks["future"]:
                        alt["future_n"] = _future_number(dupe.cat)
                    entry["alt"] = alt
                    entry["lit"] = entry["target"] or alt["target"]

            cells.append(entry)

        return cells

    has_guaranteed = any(group["guaranteed"] for group in groups)
    rows = [
        {
            "pos": pos,
            "a": entries(2 * (pos - 1)),
            "b": entries(2 * (pos - 1) + 1),
            "a_details": cell_details(2 * (pos - 1)),
            "b_details": cell_details(2 * (pos - 1) + 1),
            "ga": guaranteed_entries(2 * (pos - 1)) if has_guaranteed else [],
            "gb": guaranteed_entries(2 * (pos - 1) + 1) if has_guaranteed else [],
        }
        for pos in range(1, max_pos + 1)
    ]
    legend = [
        {
            "tag": g["tag"],
            "names": _titled(g["names"], titles),
            "currency": currencies.get(g["rep"], ""),
        }
        for g in groups
    ]
    if future is not None:
        # The stepper posts its count for every run name its group merges (equivalent
        # banners share one pool, so one padding count). ``keys`` carries the raw run
        # names - the legend shows titles, but the roller keys banners by run name.
        # ``future_chips`` are this banner's added placeholders as toggleable targets:
        # padding qualifies each name by the banner, so a group with padding is a single
        # banner (its rep), and Future Uber 1..n there are distinct searchable units.
        for entry, group in zip(legend, groups, strict=True):
            entry["keys"] = json.dumps(group["names"])
            count = max((future.get(name, 0) for name in group["names"]), default=0)
            entry["future"] = count
            entry["future_chips"] = [
                {"name": f"Future Uber {n} @ {group['rep']}", "n": n} for n in range(1, count + 1)
            ]

    return {
        "legend": legend,
        "rows": rows,
        # How many banners stack in a cell: the tag chip only shows when there's more than
        # one. Counted here, not per cell - the table asks four times a row.
        "multi": len(legend),
        "has_guaranteed": has_guaranteed,
        "has_shared": bool(marks.shared or marks.gshared),
        "has_currency": any(entry["currency"] for entry in legend),
        "show_future": future is not None,
        "padded": bool(future) and any(future.values()),
    }


def _pos_label(index, guaranteed=False):
    """godfat's position notation for a stream index: the 1-based position and its track
    letter, with a trailing ``G`` for a guaranteed-column hit (e.g. ``108B``, ``11BG``)."""
    return f"{index // 2 + 1}{'B' if index & 1 else 'A'}{'G' if guaranteed else ''}"


def find_cats(
    banner_pulls,
    targets,
    guaranteed=None,
    include_guaranteed=True,
    wishlist=(),
    horizon=MAX_TRACK_LENGTH,
    pool=None,
    owned=(),
    wishlisted=(),
    pks=None,
):
    """The unified targets panel (godfat's "Find next", scoped to the cats you pick): one
    row per wanted name, carrying the same rarity / owned ✓ / wishlisted ★ marks the picker
    shows, plus its earliest position in the rolled tracks. The plan's target picker,
    wishlist and toggled future ubers feed it - no automatic set, so the panel never floods
    a fest or capsule pool.

    ``targets`` and ``wishlist`` are both ``{name: rarity}`` maps - the cats you explicitly
    picked (future-uber targets included) and (when "search my wishlist" is on) your unowned
    wanted cats. Every one is reported: at its earliest position, as a trailing ``{horizon}+``
    (godfat's roll ceiling) when it's on these banners but never surfaces in the window, or
    as ``unreachable`` when no selected banner carries it at all. A wishlist entry that isn't
    also an explicit pick is flagged ``wishlist``; on a name clash the explicit pick wins.

    ``pool`` (the selected banners' droppable-cat set) scopes the wishlist to what these
    banners can actually give: a wishlisted cat that isn't in ``pool`` is dropped rather than
    listed, so turning on "search my wishlist" lists only cats these banners offer - the same
    rule the plan uses. An explicit pick off ``pool`` is kept but flagged ``unreachable`` (the
    ⚠ row), so a deliberate search still says "not on these banners". Future-uber picks are in
    their padded pool by construction, so they never flag unreachable. ``pool`` of None means
    no scoping.

    ``owned`` / ``wishlisted`` are the name sets behind the ✓ / ★ chip marks; ``pks``
    ({name: Cat pk}) tags real-cat rows so the client can remove a pick (future ubers carry
    no pk - they're removed via their legend toggle).

    Each found cat lands once, at its earliest stream index across every banner and both
    tracks. When ``include_guaranteed`` a guaranteed-column appearance counts too, but only
    when it comes strictly earlier than a normal cell (a tie keeps the plain roll). Returns
    items sorted by position (misses last)."""
    targets = dict(targets)
    wishlist = dict(wishlist)
    owned = set(owned)
    wishlisted = set(wishlisted)
    pks = pks or {}
    if pool is not None:
        # Drop wishlist-only cats these banners can't give (kills the off-banner flood); an
        # explicit pick is kept even off-pool, so it can flag unreachable below.
        wishlist = {name: r for name, r in wishlist.items() if name in targets or name in pool}
    wanted = {**wishlist, **targets}  # rarity map of everything to report; picks win a clash
    if not wanted:
        return []

    guaranteed = guaranteed or {}
    best = {}  # name -> (earliest index, was it a guaranteed-column hit, rarity)

    def offer(name, rarity, index, is_guaranteed):
        if name in wanted:
            current = best.get(name)
            if current is None or index < current[0]:
                best[name] = (index, is_guaranteed, str(rarity))

    for name, pulls in banner_pulls.items():
        for tp in pulls:
            offer(tp.cat, tp.rarity, stream_index(tp.position, tp.track), False)
        if include_guaranteed:
            for tp in guaranteed.get(name, ()):
                if tp.cat:
                    offer(tp.cat, tp.rarity, stream_index(tp.position, tp.track), True)

    def is_wish(name):
        # A wishlist cat that isn't also an explicit pick: the panel stars it, the same "I
        # want this" mark the track uses, so the two kinds of cat it mixes stay distinct.
        return name in wishlist and name not in targets

    def marks(name):
        # The chip marks and remove affordance every row carries, matching the picker.
        return {
            "wishlist": is_wish(name),
            "owned": name in owned,
            "wanted": name in wishlisted,
            "pk": pks.get(name),
            "future": is_future_uber(name),
            "future_n": _future_number(name),
            "banner": future_uber_banner(name),
        }

    items = [
        {
            "name": name,
            "rarity": rarity,
            "index": index,
            "guaranteed": is_guaranteed,
            "pos": _pos_label(index, is_guaranteed),
            "found": True,
            "unreachable": False,
            **marks(name),
        }
        for name, (index, is_guaranteed, rarity) in best.items()
    ]
    items.sort(key=lambda item: (item["index"], item["guaranteed"], item["name"]))

    # Wanted cats that never turned up trail the found ones. A pick no selected banner
    # carries at all (off-pool, real cat) is ``unreachable`` - the ⚠ row, no cell to jump
    # to; one that IS on these banners but doesn't roll within the window ceilings to
    # godfat's "999+" (index None -> the template renders it unclickable).
    for name in sorted(set(wanted) - best.keys()):
        row = marks(name)
        unreachable = pool is not None and name not in pool and not row["future"]
        items.append(
            {
                "name": name,
                "rarity": wanted[name],
                "index": None,
                "guaranteed": False,
                "pos": "" if unreachable else f"{horizon}+",
                "found": False,
                "unreachable": unreachable,
                **row,
            }
        )

    return items


def plan_highlight(option, equivalents):
    """The plan's TrackMarks: a normal pull lights its track cell, a guaranteed pull the
    guaranteed COLUMN at the multi's first roll (where godfat shows the uber you get). The
    swappable-banner marks (``shared``/``gshared``, plan_shared) are left empty for the
    caller to fill in."""
    marks = TrackMarks()
    for pull in option.plan.pulls:
        rep = _representative(pull.banner_id, equivalents)
        path, targets = (
            (marks.gpath, marks.gtargets) if pull.guaranteed else (marks.path, marks.targets)
        )
        path.setdefault(rep, set()).add(pull.position)
        if pull.cat in option.targets:
            targets.setdefault(rep, {})[pull.position] = pull.cat

    # Number the cells by the step (merged leg) they belong to: one in-game action -
    # a run of single pulls, or a multi and its guaranteed column - shares a number.
    for n, leg in enumerate(option.plan.legs, start=1):
        for pull in leg.pulls:
            rep = _representative(pull.banner_id, equivalents)
            table = marks.gsteps if pull.guaranteed else marks.steps
            table.setdefault(rep, {})[pull.position] = n

    return marks


def _move_walk(graph, move, last):
    """Replay one plan move on ``graph``, carrying the cat you got last (``last``) the
    same way the search walked it: a rare that repeats it rerolls, and a guaranteed multi
    whose first roll comes up as a dupe gives the duped column's uber. Returns (outcomes
    lined up with move.pulls, the cat you have after the move), or None when the walk runs
    off the end of the rolled window or the guaranteed column is missing."""
    first = graph.resolve(move.pulls[0].position, last)
    if first is None:
        return None

    outcomes = []
    for pull in move.pulls:
        if pull.guaranteed:
            outcome = graph.guaranteed(pull.position, duped=first.switched)
        else:
            outcome = graph.resolve(pull.position, last)
        if outcome is None:
            return None

        outcomes.append(outcome)
        last = outcome.cat

    return outcomes, last


def _serves_move(other, other_names, own_outcomes, move, targets, multis, last):
    """The cat banner ``other`` would end up holding after rolling this whole move, or
    None when the move doesn't fit there: the multi must be on offer at the same size and
    price, every pull must land where the original walk did (a dupe on one side steps
    differently), and a pull that collects a target must still give that exact cat - a
    filler pull is allowed to give a different one."""
    if move.kind != "Single pull":
        guaranteed = any(pull.guaranteed for pull in move.pulls)
        offered = (m for name in other_names for m in multis.get(name, ()))
        if not any(
            m.rolls == len(move.pulls) and m.cost == move.cost and m.guaranteed == guaranteed
            for m in offered
        ):
            return None

    walk = _move_walk(other, move, last)
    if walk is None:
        return None

    outcomes, end = walk
    for pull, own, mine in zip(move.pulls, own_outcomes, outcomes, strict=True):
        if not pull.guaranteed and mine.next_position != own.next_position:
            return None
        if pull.cat in targets and mine.cat != pull.cat:
            return None

    return end


def plan_shared(option, graphs, equivalents, multis=None, exclude=()):
    """Which OTHER selected banners each of a plan's moves can be rolled on without
    breaking the plan - the swappable steps. Stricter than equivalent_banners in one way
    and looser in another: only the pulls the plan actually makes have to line up, not
    the whole rolled window, and a filler pull just has to keep the same walk (the cat
    there can differ); but a pull that collects a target still has to give that cat.

    A move is one in-game action: a single pull matches where the walk holds; a multi
    needs its whole chain to walk the same way and the same multi on offer at the same
    price. The plan's walk is replayed path-aware (_move_walk): the cat you got before
    each move decides its dupes. A swapped move that ends on a different filler cat is
    only shared when the plan's NEXT pull still comes out the same - a dupe that fires on
    one side only would break everything after it. Banners named in ``exclude`` (the
    capped Platinum/Legend gachas - they run on their own scarce tickets, a totally
    different price) never count.

    Returns ``(shared, gshared)``: the stream indices to mark, per other representative
    banner - normal cells and guaranteed columns."""
    multis = multis or {}
    by_name = {graph.banner_id: graph for graph in graphs}

    groups: dict[str, list[str]] = {}
    for name in by_name:
        groups.setdefault(_representative(name, equivalents), []).append(name)

    excluded = {rep for rep, names in groups.items() if any(name in exclude for name in names)}
    shared: dict[str, set[int]] = {}
    gshared: dict[str, set[int]] = {}
    moves = option.plan.moves
    last = ""
    for index, move in enumerate(moves):
        own = _representative(move.banner_id, equivalents)
        walk = _move_walk(by_name[move.banner_id], move, last)
        if walk is None:  # can't happen for a plan the search produced; stay safe
            break

        own_outcomes, own_end = walk
        follow = moves[index + 1] if index + 1 < len(moves) else None
        for rep, names in groups.items():
            if rep == own or rep in excluded:
                continue

            end = _serves_move(
                by_name[rep], names, own_outcomes, move, option.targets, multis, last
            )
            if end is None:
                continue

            if follow is not None and end != own_end:
                nxt = by_name[follow.banner_id]
                start = follow.pulls[0].position
                if nxt.resolve(start, own_end) != nxt.resolve(start, end):
                    continue

            for pull in move.pulls:
                into = gshared if pull.guaranteed else shared
                into.setdefault(rep, set()).add(pull.position)

        last = own_end

    return shared, gshared


def trace_marks(
    banner_pulls,
    rerolls,
    equivalents,
    tag,
    index,
    last_cat="",
    multis=None,
    guaranteed_pulls=None,
    guaranteed=False,
    guaranteed_sizes=None,
    guaranteed_rerolls=None,
    reroll=False,
):
    """Plan-style marks for a clicked cell (godfat's pick), on the clicked banner (its
    legend ``tag``). The single-pull walk from the table start (1A) tries to reach the
    cell:

    - **Reachable** - the clean chain of singles lands on it: light that whole walk, drop
      the gold target pill on the cell, and add plan_shared's dashes on every walked step
      another selected banner could roll without changing the path.
    - **Unreachable** - a dupe/track-change stands between 1A and the cell on this seed, so
      no run of straight singles gets there: mark ONLY the clicked cat, nothing before it
      (godfat's behaviour). No path, no shared dashes.

    ``guaranteed`` marks the guaranteed COLUMN instead (``trace_guaranteed`` from the
    click): the uber a guaranteed multi awards if started on that cell, needing
    ``guaranteed_pulls`` for the grid. Like godfat, the multi's own draws light too:
    ``guaranteed_sizes`` ({banner name: multi length}) says how many singles the multi
    plays from the clicked cell before its last roll is swapped for the uber. A stale
    click (unknown tag, cell beyond the rolled window, or a guaranteed click on a banner
    with no guarantee there) marks nothing.

    ``reroll`` marks the "if dupe" branch instead of the clean roll (a click on the cell's
    dupe line): the reroll a dupe arrival lands on for a normal cell, or - with
    ``guaranteed`` - the uber a guaranteed multi whose first roll dupes ends on (needs the
    ``guaranteed_rerolls`` column). It targets a different cat than the clean click, so the
    two mark separately.

    Every trace also stripes the cell the seed continues on afterwards (``nexts``,
    godfat's next position): the clicked pull's own continuation - nominal (+2) for an
    unreachable cell - or the guaranteed multi's landing, one half-step past its
    swapped final roll."""
    groups = _banner_groups(
        banner_pulls, rerolls, equivalents, guaranteed_pulls, guaranteed_rerolls
    )
    picked = next((g for g in groups if g["tag"] == str(tag)), None)
    if picked is None or index not in picked["grid"]:
        return TrackMarks()

    graph, rep = picked["graph"], picked["rep"]
    # A guaranteed click needs the column's uber (the reroll column for an "if dupe"
    # click); bail when this banner has none there.
    gcolumn = picked["guaranteed_rerolls"] if reroll else picked["guaranteed"]
    gpull = gcolumn.get(index) if guaranteed else None
    if guaranteed and (gpull is None or not gpull.cat):
        return TrackMarks()

    # An "if dupe" click on a normal cell targets that cell's reroll; bail when the cell
    # has no rare-dupe branch to mark.
    branch = graph.reroll(index) if reroll else None
    if reroll and not guaranteed and (branch is None or not branch.cat):
        return TrackMarks()

    walk, last, at = [], last_cat, 0
    while at <= index:
        outcome = graph.resolve(at, last)
        if outcome is None:
            break

        walk.append((at, outcome))
        if at == index:
            break
        last, at = outcome.cat, outcome.next_position

    reached = bool(walk) and walk[-1][0] == index
    # Which branch the straight chain takes at the cell: the reroll (it dupes on arrival)
    # or the clean roll. A click picks a branch; the walk in lights only when the chain
    # agrees with the pick - the other branch is a "had you arrived otherwise" pill alone.
    duped_arrival = reached and walk[-1][1].switched
    walked = {step for step, _ in walk} if reached and duped_arrival == reroll else set()

    if guaranteed:
        # The gold pill sits on the picked branch's uber (galt_targets pins it to the
        # "if dupe" line on a reroll pick - the two columns can award the same name). The
        # multi's own draws light either way: starting it on the clicked cell plays through
        # those cells whether or not the straight chain agrees with the picked branch.
        marks = TrackMarks(gtargets={rep: {index: gpull.cat}})
        if reroll:
            marks.galt_targets = {rep: {index}}
        sizes = guaranteed_sizes or {}
        size = max((sizes.get(name, 0) for name in picked["names"]), default=0)
        # godfat lights what the multi itself draws: its first draw is the clicked branch
        # (the reroll's hop for an "if dupe" pick, the clean roll otherwise), then size - 2
        # more singles along the play chain (dupes hop like any single). The final roll is
        # swapped for the uber - its cell's shown cat is never obtained, so it stays unlit -
        # and the seed continues one half-step past it, track flipped: that landing cell
        # gets the striped next mark.
        steps = set(walked)
        first = branch if reroll else graph.resolve(index)
        if size >= 2 and first is not None:
            steps.add(index)  # the multi's first draw (already walked when the chain agrees)
            last, at = first.cat, first.next_position
            for _ in range(size - 2):
                outcome = graph.resolve(at, last)
                if outcome is None:  # the multi runs off the rolled window
                    break

                steps.add(at)
                last, at = outcome.cat, outcome.next_position
            else:
                marks.nexts = {rep: {at + 1}}

        if steps:
            marks.path = {rep: steps}
            marks.gpath = {rep: {index}}
        return marks

    # An "if dupe" click marks the reroll branch: pill on the reroll cat, the walk in lit
    # only when the straight chain really dupes here, and the striped next past the
    # reroll's extra hop - the track switch the branch takes.
    if reroll:
        return TrackMarks(
            path={rep: walked} if walked else {},
            targets={rep: {index: branch.cat}},
            nexts={rep: {branch.next_position}},
        )

    if not reached or duped_arrival:
        # The straight chain can't hand you the clean roll here (it never arrives, or it
        # dupes on arrival and rerolls): pill the nominal cat alone, striping its own
        # same-track continuation (+2) - no faked route in.
        return TrackMarks(
            targets={rep: {index: picked["grid"][index].cat}},
            nexts={rep: {index + 2}},
        )

    target = walk[-1][1].cat
    marks = TrackMarks(
        path={rep: {step for step, _ in walk}},
        targets={rep: {index: target}},
        nexts={rep: {walk[-1][1].next_position}},
    )
    # The walk replayed as a plan of single pulls: exactly what plan_shared swaps.
    pulls = tuple(Pull(step, rep, outcome.cat, outcome.rarity) for step, outcome in walk)
    moves = tuple(Leg(rep, "Single pull", 0, (pull,)) for pull in pulls)
    option = SubsetPlan(frozenset({target}), Path(pulls, 0, 0, moves))
    graphs = [group["graph"] for group in groups]
    marks.shared, marks.gshared = plan_shared(option, graphs, equivalents, multis)

    return marks


def _walked_outcome(graph, pull, before):
    """The outcome the plan's walk actually took at ``pull``: resolve with the cat got
    just before it, and let the recorded cat pick the reroll branch when the graph's
    data can't say on its own (a plan replayed without its history)."""
    resolved = graph.resolve(pull.position, before)
    for outcome in (resolved, graph.reroll(pull.position)):
        if outcome is not None and outcome.cat == pull.cat:
            return outcome

    return resolved


def plan_seed(plan, graphs):
    """The RNG state after a plan's last draw - what the seed becomes once the plan is
    actually rolled ("apply plan" jumps to it). The plan records its whole walk, so the
    last pull is worked out from the cat you got just before it: a dupe - even one only
    this path triggers - lands on its reroll's seed, and a guaranteed multi whose first
    roll came up duped reads the duped column's."""
    if not plan.pulls:
        return None

    last = plan.pulls[-1]
    graph = next((g for g in graphs if g.banner_id == last.banner_id), None)
    if graph is None:
        return None

    if last.guaranteed:
        # The multi started duped iff its first roll (the recorded pull at the same
        # position) got the reroll rather than the clean cat.
        inner = next(
            (
                p
                for p in plan.pulls
                if p.position == last.position
                and p.banner_id == last.banner_id
                and not p.guaranteed
            ),
            None,
        )
        nominal = graph.resolve(last.position)
        duped = inner is not None and nominal is not None and inner.cat != nominal.cat
        forced = graph.guaranteed(last.position, duped=duped) or graph.guaranteed(last.position)

        return forced.seed if forced else None

    before = plan.pulls[-2].cat if len(plan.pulls) > 1 else ""
    outcome = _walked_outcome(graph, last, before)

    return outcome.seed if outcome is not None else None


def plan_landing(plan, graphs):
    """The stream index the seed sits on after the plan's last draw - the cell that
    becomes the new 1A once the plan is applied, striped in the track as your next
    pull. A normal last pull continues where its walked outcome says (a dupe hops
    further, flipping the track); a guaranteed multi lands one half-step past its
    swapped final roll - the cell after its last normal draw (the pull just before the
    guaranteed one, which a guaranteed leg always records first). None when the plan is
    empty or the landing can't be worked out."""
    if not plan.pulls:
        return None

    last = plan.pulls[-1]
    graph = next((g for g in graphs if g.banner_id == last.banner_id), None)
    if graph is None:
        return None

    if last.guaranteed:
        if len(plan.pulls) < 2:
            return None

        before = plan.pulls[-3].cat if len(plan.pulls) > 2 else ""
        outcome = _walked_outcome(graph, plan.pulls[-2], before)

        return outcome.next_position + 1 if outcome is not None else None

    before = plan.pulls[-2].cat if len(plan.pulls) > 1 else ""
    outcome = _walked_outcome(graph, last, before)

    return outcome.next_position if outcome is not None else None


def plan_summary(plans, equivalents, owned=None, wanted=None, titles=None):
    """Per-option summary: targets, cost, and per-banner-leg rolls + cat sequence.
    Each cat carries the same marks as its track cell (target / owned / wanted / new).
    ``titles`` (display_titles) shortens the leg headers' banner names."""
    owned = owned or set()
    wanted = wanted or set()
    titles = titles or {}
    summaries = []

    for option in plans:
        legs = []
        last_banner = None

        for leg in option.plan.legs:
            rolls = len(leg.pulls)
            # Single pulls are paid per draw with a ticket (free) or 150 catfood;
            # leg.cost only counts the catfood ones, so the rest are ticket-funded. A
            # capsule leg's tickets are its own scarce currency (leg.currency), marked apart.
            funded = rolls - leg.cost // CATFOOD_PER_DRAW if leg.kind == "Single pull" else 0
            tickets = funded if not leg.currency else 0
            legs.append(
                {
                    "n": len(legs) + 1,
                    "names": _titled(equivalents.get(leg.banner_id, [leg.banner_id]), titles),
                    "new_banner": leg.banner_id != last_banner,
                    "kind": leg.kind,
                    "kind_label": _kind_label(leg.kind),
                    "cost": leg.cost,
                    "tickets": tickets,
                    "currency": leg.currency,
                    "platinum": funded if leg.currency == "platinum" else 0,
                    "legend": funded if leg.currency == "legend" else 0,
                    "rolls": rolls,
                    "targets": [pull.cat for pull in leg.pulls if pull.cat in option.targets],
                    "cats": [
                        {
                            "name": pull.cat,
                            "target": pull.cat in option.targets,
                            **_collection_marks(pull.cat, str(pull.rarity), owned, wanted),
                        }
                        for pull in leg.pulls
                    ],
                }
            )
            last_banner = leg.banner_id

        summaries.append(
            {
                "targets": sorted(option.targets),
                "cost": option.plan.cost,
                "tickets_used": option.plan.tickets_used,
                "platinum_used": option.plan.platinum_used,
                "legend_used": option.plan.legend_used,
                "cost_label": cost_label(
                    option.plan.tickets_used,
                    option.plan.cost,
                    option.plan.platinum_used,
                    option.plan.legend_used,
                ),
                "cats": "|".join(option.plan.cats),
                "legs": legs,
            }
        )

    return summaries


# Unobtainable picks are always dropped first (in _subset_plans); of what's left, the exact
# per-subset breakdown is exponential - 2^n searches AND 2^n accordion rows - so it only runs
# when few enough are obtainable. Past this many, wishlist searches get the bounded view.
SUBSET_TARGET_LIMIT = 10

# Past this many result rows the accordion gets a cat filter above it: a handful of plans
# reads fine as a list, a few hundred needs a way to say "only the ones with Gilgamesh".
PLAN_FILTER_ROWS = 12

# Frontier width for the big-wishlist fallback's whole-set beam search. 500, not 200: on a
# 16-cat collab wishlist 200 settles for 9600 catfood-equivalent in 0.5s where 500 finds
# 9450 in 1.2s, and 1000/2000/4000 all return that same plan - the frontier stops paying
# right about here, so the extra second buys the plateau and nothing past it costs less.
_WISHLIST_BEAM_WIDTH = 500


def _missing_subsets(items, found_keys):
    """Every not-yet-found subset of ``items``, biggest first. Exponential in ``items`` -
    callers keep it under SUBSET_TARGET_LIMIT."""
    return [
        sorted(combo)
        for size in range(len(items), 0, -1)
        for combo in combinations(items, size)
        if frozenset(combo) not in found_keys
    ]


def _wishlist_plans(graphs, wanted, start, multis, ticket_value, banner_currency):
    """Bounded plans for when even the obtainable targets are too many to list out one by
    one: the whole set in a single beam search (fast, not guaranteed optimal) plus each
    target on its own, exactly. Linear in the wishlist where the full breakdown would be
    exponential. Returns ``(plans, inexact keys)`` - the beam's row is the only one that
    isn't proven cheapest, and the UI says so rather than quietly calling it the best."""
    found = []
    inexact = set()
    search = dict(multis=multis, ticket_value=ticket_value, banner_currency=banner_currency)
    full = beam_search(graphs, wanted, start, _WISHLIST_BEAM_WIDTH, **search)
    got = frozenset(wanted)
    if full is None:
        # Nothing buys the whole wishlist on this budget - which is the usual case, and
        # answering it with nothing but one-cat plans reads as "the planner gave up". Ask
        # for the biggest haul the budget does buy instead, and list what it gets.
        full = beam_search(graphs, wanted, start, _WISHLIST_BEAM_WIDTH, partial=True, **search)
        got = frozenset(wanted) & frozenset(full.cats) if full is not None else frozenset()
    # One cat is already covered exactly by the per-cat plans below, so a haul that small
    # would only duplicate a row - and a worse one, since the beam doesn't prove cheapest.
    if full is not None and len(got) > 1:
        found.append(SubsetPlan(got, full))
        inexact.add(got)

    for cat in wanted:
        single = astar(graphs, {cat}, start, **search)
        if single is not None:
            found.append(SubsetPlan(frozenset({cat}), single))

    found.sort(key=lambda sp: (-len(sp.targets), sp.plan.cost))

    return found, inexact


def _subset_plans(graphs, targets, start, multis, ticket_value, banner_currency):
    """The plan rows behind subset_solutions: ``(found plans, missing target-lists, keys
    whose plan is a bounded search rather than a proven-cheapest one)``.

    Picks that can't drop on any selected banner are filtered out first - out of the search
    and the subset enumeration alike, since each one otherwise multiplies the missing rows -
    and reported as one flat "Not found" row apiece. Of the rest, up to SUBSET_TARGET_LIMIT
    get the exact per-subset breakdown; past that it's the bounded whole-set + per-cat view
    (_wishlist_plans), too many subsets to list one by one (a 100-cat wishlist is 2^100)."""
    search = dict(multis=multis, ticket_value=ticket_value, banner_currency=banner_currency)
    items = sorted(set(targets))

    # Picks that can't drop on any selected banner are dropped up front - out of the search
    # AND the subset enumeration - since an unreachable cat otherwise multiplies the missing
    # rows into every combo it appears in (a few of them used to flood the page). Each still
    # gets one flat "Not found" row below, so you can see it just isn't available here.
    pool = sorted(obtainable(graphs, items))
    pooled = set(pool)
    unobtainable = [[cat] for cat in items if cat not in pooled]

    if len(pool) <= SUBSET_TARGET_LIMIT:
        found = solve_subsets(graphs, pool, start, **search)
        missing = _missing_subsets(pool, {sp.targets for sp in found})
        inexact = frozenset()
    else:
        found, inexact = _wishlist_plans(graphs, pool, start, **search)
        found_keys = {sp.targets for sp in found}
        missing = [pool] if frozenset(pool) not in found_keys else []
        missing += [[cat] for cat in pool if frozenset({cat}) not in found_keys]

    return found, missing + unobtainable, inexact


def subset_solutions(
    pulls,
    rerolls,
    equivalents,
    targets,
    *,
    tickets,
    catfood,
    platinum=0,
    legend=0,
    guaranteed_pulls=None,
    multis=None,
    ticket_value=CATFOOD_PER_DRAW,
    banner_currency=None,
    owned=None,
    wanted=None,
    titles=None,
    guaranteed_rerolls=None,
    last_cat="",
    debuts=None,
    unit_ids=None,
    tiers=None,
    detail=None,
):
    """Every non-empty target subset and its best plan, biggest-then-cheapest, with the
    unreachable subsets listed after. Reachable ones carry the steps + highlighted track
    to render on demand; unreachable ones are flagged so the UI can say "Not found".

    ``last_cat`` is the pull you got just before this view (the dupe memory): if the
    search's first roll lands on a cell that repeats it, it comes up as a dupe. The
    subset/plan breakdown itself is _subset_plans.

    ``detail`` caps how many of the ranked rows carry a built track; the rest come back
    summary-only, for subset_plan to fill in when their row is opened. The exact breakdown
    is 2^n rows, and a track apiece renders to hundreds of megabytes of HTML - past what a
    browser will take, let alone what anyone reads. None builds every one."""
    graphs = build_graphs(pulls, guaranteed_pulls, rerolls, guaranteed_rerolls)
    start = _start_state(tickets, catfood, platinum, legend, last_cat)
    found, missing, inexact = _subset_plans(
        graphs, targets, start, multis, ticket_value, banner_currency
    )
    track_args = dict(
        owned=owned,
        guaranteed=guaranteed_pulls,
        wanted=wanted,
        titles=titles,
        debuts=debuts,
        unit_ids=unit_ids,
        tiers=tiers,
        currencies=_currencies(banner_currency, equivalents),
        guaranteed_rerolls=guaranteed_rerolls,
    )
    solutions = []

    for index, sp in enumerate(found):
        solution = _plan_row(
            sp,
            graphs,
            pulls,
            rerolls,
            equivalents,
            multis,
            banner_currency,
            owned,
            wanted,
            titles,
            track=detail is None or index < detail,
            track_args=track_args,
        )
        # Exact = this really is the cheapest plan for those cats. Past SUBSET_TARGET_LIMIT
        # the whole-set row comes from the beam instead, which can only promise "best found".
        solution["exact"] = sp.targets not in inexact
        solutions.append(solution)

    for row in missing:
        solutions.append({"targets": row, "found": False})

    # Every row says how many of your cats it gets, against the total the view passes in.
    for solution in solutions:
        solution["size"] = len(solution["targets"])

    return solutions


def subset_plan(
    pulls,
    rerolls,
    equivalents,
    targets,
    *,
    tickets,
    catfood,
    platinum=0,
    legend=0,
    guaranteed_pulls=None,
    multis=None,
    ticket_value=CATFOOD_PER_DRAW,
    banner_currency=None,
    owned=None,
    wanted=None,
    titles=None,
    guaranteed_rerolls=None,
    last_cat="",
    debuts=None,
    unit_ids=None,
    tiers=None,
):
    """One named subset's cheapest plan, with its steps and highlighted track - the body of
    an accordion row, solved when that row is opened. Exact (A*), since a single set is one
    search; the breakdown it belongs to is what's exponential, not this.

    Returns None when those cats have no plan within the budget."""
    graphs = build_graphs(pulls, guaranteed_pulls, rerolls, guaranteed_rerolls)
    plan = astar(
        graphs,
        sorted(targets),
        _start_state(tickets, catfood, platinum, legend, last_cat),
        multis=multis,
        ticket_value=ticket_value,
        banner_currency=banner_currency,
    )
    if plan is None:
        return None

    return _plan_row(
        SubsetPlan(frozenset(targets), plan),
        graphs,
        pulls,
        rerolls,
        equivalents,
        multis,
        banner_currency,
        owned,
        wanted,
        titles,
        track=True,
        track_args=dict(
            owned=owned,
            guaranteed=guaranteed_pulls,
            wanted=wanted,
            titles=titles,
            debuts=debuts,
            unit_ids=unit_ids,
            tiers=tiers,
            currencies=_currencies(banner_currency, equivalents),
            guaranteed_rerolls=guaranteed_rerolls,
        ),
    )


def _start_state(tickets, catfood, platinum, legend, last_cat):
    """The search's opening state: position 0 with the budget you have."""
    return State(
        0,
        tickets,
        catfood // CATFOOD_PER_DRAW,
        frozenset(),
        platinum_left=platinum,
        legend_left=legend,
        last_cat=last_cat,
    )


def _currencies(banner_currency, equivalents):
    """The capsule banners each render under one representative name; tag those so the track
    legend can badge them and their lit path cells read as platinum/legend pulls."""
    return {
        _representative(name, equivalents): currency
        for name, currency in (banner_currency or {}).items()
    }


def _plan_row(
    sp,
    graphs,
    pulls,
    rerolls,
    equivalents,
    multis,
    banner_currency,
    owned,
    wanted,
    titles,
    *,
    track,
    track_args,
):
    """One accordion row for a solved subset. ``track`` off leaves out the highlighted
    table (and the highlighting only it uses), for a row whose body isn't being shown."""
    solution = plan_summary([sp], equivalents, owned, wanted, titles)[0]
    solution["found"] = True
    solution["seed_after"] = plan_seed(sp.plan, graphs)
    # The plan's final pull, remembered with seed_after: applying the plan can then
    # flag a dupe on the very first roll of the advanced view.
    solution["last_cat"] = sp.plan.pulls[-1].cat if sp.plan.pulls else ""
    if not track:
        return solution

    marks = plan_highlight(sp, equivalents)
    marks.shared, marks.gshared = plan_shared(
        sp, graphs, equivalents, multis, exclude=set(banner_currency or ())
    )
    # Stripe where the plan drops you: the cell the seed continues on after its
    # last draw, on the banner that draw was rolled on.
    landing = plan_landing(sp.plan, graphs)
    if landing is not None:
        marks.nexts = {_representative(sp.plan.pulls[-1].banner_id, equivalents): {landing}}
    solution["track"] = build_tracks(pulls, rerolls, equivalents, marks, **track_args)

    return solution


def unit_match_report() -> tuple[dict[str, int], list[str]]:
    """Match every imported cat name against the canonical catalogue; return the
    {name: unit_id} matches and the names with no canonical unit (gaps to chase)."""
    return match_names(Cat.objects.values_list("name", flat=True), name_index(Unit.objects.all()))


def import_units(records: Iterable[Mapping]) -> int:
    """Upsert the canonical catalogue from units.json records; return the new-unit count."""
    created = 0
    for record in records:
        _unit, was_created = Unit.objects.update_or_create(
            unit_id=record["id"],
            defaults={
                "name": record["name"],
                "rarity": record.get("rarity", ""),
                "forms": record.get("forms", []),
                "set_name": record.get("set", ""),
            },
        )
        created += was_created
    bump_catalogue()

    return created


def auto_wishlist(profile_pks: Iterable[int], unit_pks: Iterable[int]) -> None:
    """Star ``unit_pks`` for each of ``profile_pks``, skipping the units a player owns."""
    unit_pks = list(unit_pks)
    owned = set(
        Profile.owned.through.objects.filter(unit_id__in=unit_pks).values_list(
            "profile_id", "unit_id"
        )
    )
    through = Profile.wanted.through
    through.objects.bulk_create(
        [
            through(profile_id=profile, unit_id=unit)
            for profile in profile_pks
            for unit in unit_pks
            if (profile, unit) not in owned
        ],
        ignore_conflicts=True,
    )


def new_cat_units(today: date | None = None) -> models.QuerySet[Unit]:
    """The units debuting on a live or upcoming run - the cats new to the game right now."""
    today = today or date.today()
    debuts = live_run_debuts()
    names = {
        name
        for event in load_events()
        if event.end >= today
        for name in debuts.get(event.event_id, ())
    }

    return Unit.objects.filter(name__in=names)


COLLECTION_FORMAT = 1


def export_collection(profile: Profile) -> dict:
    """The player's owned and wishlisted units as a portable snapshot. Each entry keeps the
    unit_id (the canonical PONOS id, identical across installs) and its name for readability
    and as a fallback key. The raw owned/wanted flags are exported as-is - a wishlist star
    can sit on an owned unit - so importing the snapshot reproduces the marks exactly."""

    def entries(mark):
        rows = profile.units(mark).values("unit_id", "name")
        return [{"id": r["unit_id"], "name": r["name"]} for r in rows]

    return {
        "neko_collection": COLLECTION_FORMAT,
        "owned": entries("owned"),
        "wanted": entries("wanted"),
    }


def _resolve_units(entries: Iterable[Mapping]) -> tuple[set[int], list]:
    """The unit pks named by an export list, matched by unit_id and falling back to name for
    anything the id misses (provisional/local stand-ins). Returns the pks and the entries
    that matched nothing."""
    entries = [e for e in entries if isinstance(e, Mapping)]
    by_id = dict(
        Unit.objects.filter(unit_id__in=[e.get("id") for e in entries]).values_list("unit_id", "pk")
    )
    by_name = dict(
        Unit.objects.filter(name__in=[e.get("name") for e in entries]).values_list("name", "pk")
    )
    pks, missing = set(), []
    for entry in entries:
        pk = by_id.get(entry.get("id")) or by_name.get(entry.get("name"))
        if pk is None:
            missing.append(entry.get("name") or entry.get("id"))
        else:
            pks.add(pk)

    return pks, missing


def import_collection(profile: Profile, data: Mapping) -> dict:
    """Restore the player's owned/wishlist marks from an export snapshot. Authoritative: a
    unit ends up owned/wanted iff the snapshot lists it, so importing replaces the active
    region's marks rather than adding to them (the other regions' stay untouched). Returns
    the matched owned/wishlist counts and any unmatched entries."""
    if not isinstance(data, Mapping) or "neko_collection" not in data:
        raise ValueError("not a Neko collection export")

    owned_pks, owned_missing = _resolve_units(data.get("owned") or [])
    wanted_pks, wanted_missing = _resolve_units(data.get("wanted") or [])
    for mark, keep in (("owned", owned_pks), ("wanted", wanted_pks)):
        marked = getattr(profile, mark)
        marked.remove(*marked.exclude(pk__in=keep))
        marked.add(*keep)

    return {
        "owned": len(owned_pks),
        "wanted": len(wanted_pks),
        "missing": owned_missing + wanted_missing,
    }


GUIDE_PAGE_CELLS = 24  # the in-game Cat Guide shows 6 x 4 units a page
_GUIDE_SNAP = 0.25  # how far off a whole page a shot's indicator may sit
_GUIDE_SESSION_MS = 24 * 60 * 60 * 1000  # every shot from one sitting: one game version


def guide_pages(units: Iterable[Unit], order: Iterable[int]) -> list[tuple[str, list[Unit]]]:
    """The in-game Cat Guide's pages as ``[(rarity, units)]``: each rarity's units in
    guide order, 24 to a page, every rarity starting on a fresh page."""
    return [
        (rarity, section[i : i + GUIDE_PAGE_CELLS])
        for rarity, section in dictionary_sections(units, order)
        for i in range(0, len(section), GUIDE_PAGE_CELLS)
    ]


@dataclass
class GuideRead:
    """What a set of Cat Guide screenshots says: the owned unit pks, or why it can't be
    trusted. Nothing is applied unless ``errors`` is empty."""

    owned: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def read_guide(shots: list[dict], pages: list[tuple[str, list[Unit]]]) -> GuideRead:
    """Match screenshots - each ``{"name", "position", "marks", "taken"}`` as the page's
    reader measured it: the indicator's 0..1 place, 24 cells of ``O`` owned / ``?``
    locked / ``.`` empty, and the file's ms timestamp - onto the guide's pages.

    Our layout is the check that the game is on the same version as our data: a guide
    with another page count puts indicators between our pages, and a rarity that gained
    or lost units shows a different number of cells on its last page. Every page must be
    there, so the result covers every unit."""
    labels = []
    for index, (rarity, _) in enumerate(pages):
        same = [i for i, (r, _) in enumerate(pages) if r == rarity]
        labels.append(
            gettext("%(rarity)s page %(n)s of %(total)s")
            % {"rarity": gettext(rarity), "n": same.index(index) + 1, "total": len(same)}
        )

    errors: list[str] = []
    taken = [shot["taken"] for shot in shots]
    if taken and max(taken) - min(taken) > _GUIDE_SESSION_MS:
        errors.append(
            gettext(
                "Take every screenshot in one go - these were taken more than a day apart, and "
                "a game update in between would shuffle the guide."
            )
        )

    seen: dict[int, tuple[str, str]] = {}
    last = len(pages) - 1
    for shot in shots:
        name, position, marks = shot["name"], shot["position"], shot["marks"]
        if position is None or marks is None:
            errors.append(
                gettext("%(name)s: not a Cat Guide page (no page bar or cell grid found).")
                % {"name": name}
            )
            continue

        spot = position * last
        index = round(spot)
        if abs(spot - index) > _GUIDE_SNAP:
            errors.append(
                gettext(
                    "%(name)s: sits between our pages - your Cat Guide has a different number "
                    "of pages than ours (%(pages)s), so the game is on another version."
                )
                % {"name": name, "pages": len(pages)}
            )
            continue

        size = len(pages[index][1])
        cells = len(marks.rstrip("."))
        if cells != size or "." in marks[:size]:
            errors.append(
                gettext(
                    "%(name)s (%(page)s): shows %(cells)s cells where ours has %(size)s - the "
                    "game is on another version, or a filter is on."
                )
                % {"name": name, "page": labels[index], "cells": cells, "size": size}
            )
            continue

        if index in seen and seen[index][1] != marks:
            errors.append(
                gettext("%(first)s and %(second)s are both %(page)s but differ.")
                % {"first": seen[index][0], "second": name, "page": labels[index]}
            )
        seen.setdefault(index, (name, marks))

    missing = [labels[i] for i in range(len(pages)) if i not in seen]
    if missing:
        errors.append(
            gettext("Missing %(count)s of %(total)s pages: %(pages)s.")
            % {"count": len(missing), "total": len(pages), "pages": ", ".join(missing)}
        )
    if errors:
        return GuideRead(errors=errors)

    owned = [
        unit.pk
        for index, (_, units) in enumerate(pages)
        for unit, mark in zip(units, seen[index][1], strict=False)
        if mark == "O"
    ]
    return GuideRead(owned=owned)


def apply_guide(profile: Profile, owned: Iterable[int], units: Iterable[Unit]) -> None:
    """Make the guide authoritative for its units: owned exactly when the shots said so.
    Units the guide doesn't show, and the wishlist, stay as they were."""
    owned = set(owned)
    guide = {unit.pk for unit in units}
    profile.owned.remove(*profile.owned.filter(pk__in=guide - owned))
    profile.owned.add(*owned)


def reconcile_provisional_units() -> tuple[int, list[str]]:
    """Merge each provisional unit into its now-canonical version by the same name: move
    its cats and every player's owned/wishlist marks onto the canonical unit, then delete
    the stand-in.
    Returns how many were merged and the names of any provisionals that still have no
    canonical match (left in place)."""
    merged = 0
    orphaned = []

    for prov in Unit.objects.filter(canonical=False):
        canonical = Unit.objects.filter(canonical=True, name=prov.name).order_by("unit_id").first()
        if canonical is None:
            orphaned.append(prov.name)
            continue

        Cat.objects.filter(unit=prov).update(unit=canonical)
        canonical.owned_by.add(*prov.owned_by.all())
        canonical.wanted_by.add(*prov.wanted_by.all())

        prov.delete()
        merged += 1
    bump_catalogue()

    return merged, orphaned


PROVISIONAL_BASE = 1_000_000  # synthetic ids for cats not yet in the catalogue


def unit_for_cat(name: str, rarity: str = "") -> Unit:
    """The catalogue unit for a cat name, creating a provisional stand-in if it isn't in the
    catalogue yet - so every cat has a stable home for its owned/wishlist marks."""
    unit = Unit.objects.filter(name=name).first()
    if unit is None:
        last = Unit.objects.filter(unit_id__gte=PROVISIONAL_BASE).order_by("-unit_id").first()
        next_id = (last.unit_id + 1) if last else PROVISIONAL_BASE
        unit = Unit.objects.create(unit_id=next_id, name=name, rarity=rarity, canonical=False)

    return unit


_BATCH = 1000  # rows per bulk statement


@transaction.atomic
def import_cats(
    banners: Mapping[str, BannerRolls],
    dates: Mapping[str, tuple[date, date]] | None = None,
) -> int:
    """Add rolled cats and their banner membership to the catalogue; return new-cat count.
    A gacha cat the schedule rolls for the first time is new to the game, so it lands on
    every auto-wishlisting player's wishlist - unless this is the region's first import,
    where every cat is "new". Written in bulk: a region's schedule rolls ~200k pulls, and
    a few queries per pull take hours against a remote database."""
    dates = dates or {}
    seeded = Cat.objects.exists()
    members = {
        name: {pull.cat for pull in (*rolls.pulls, *rolls.guaranteed)}
        for name, rolls in banners.items()
    }
    rarities = {}  # each cat's last non-empty rolled rarity
    for rolls in banners.values():
        for pull in (*rolls.pulls, *rolls.guaranteed):
            if pull.rarity.value:
                rarities[pull.cat] = pull.rarity.value

    known = set(Banner.objects.filter(name__in=members).values_list("name", flat=True))
    Banner.objects.bulk_create(
        [Banner(name=name) for name in members.keys() - known], batch_size=_BATCH
    )
    stored = {banner.name: banner for banner in Banner.objects.filter(name__in=members)}
    moved = []
    for name, banner in stored.items():
        run = dates.get(name)
        if run and (banner.start, banner.end) != run:
            banner.start, banner.end = run
            moved.append(banner)
    Banner.objects.bulk_update(moved, ["start", "end"], batch_size=_BATCH)

    names = set().union(*members.values())
    cats = {cat.name: cat for cat in Cat.objects.filter(name__in=names)}
    new = [Cat(name=name, rarity=rarities.get(name, "")) for name in names - cats.keys()]
    Cat.objects.bulk_create(new, batch_size=_BATCH)
    rerated = [
        cat for name, cat in cats.items() if name in rarities and cat.rarity != rarities[name]
    ]
    for cat in rerated:
        cat.rarity = rarities[cat.name]
    Cat.objects.bulk_update(rerated, ["rarity"], batch_size=_BATCH)

    cats = {cat.name: cat for cat in Cat.objects.filter(name__in=names)}
    unlinked = [cat for cat in cats.values() if cat.unit_id is None]
    for cat in unlinked:
        cat.unit = unit_for_cat(cat.name, cat.rarity)
    Cat.objects.bulk_update(unlinked, ["unit"], batch_size=_BATCH)

    link = Cat.banners.through
    linked = set(link.objects.filter(banner__in=stored.values()).values_list("banner_id", "cat_id"))
    pairs = {(stored[b].pk, cats[c].pk) for b, cat_names in members.items() for c in cat_names}
    link.objects.bulk_create(
        [link(banner_id=b, cat_id=c) for b, c in pairs - linked], batch_size=_BATCH
    )
    bump_catalogue()

    if seeded:
        fans = Profile.objects.filter(auto_wishlist=True).values_list("pk", flat=True)
        auto_wishlist(fans, {cats[cat.name].unit_id for cat in new if cat.rarity in GACHA_RARITIES})

    return len(new)


# ---- Normal Capsules: the normal-side gacha on its own seed ----------------------

# The columns the normal page opens with: the everyday capsule (with Superfeline)
# and the Catseye event machine the page exists to predict.
NORMAL_DEFAULT_KEYS = ("np", "ce")


# The normal-side items by the game's own item id (items.json), so each version names
# them in its own language; the basic cats and Superfeline go through the catalogue.
_NORMAL_ITEM_IDS = {
    "Speed Up": 0,
    "Treasure Radar": 1,
    "Rich Cat": 2,
    "Cat CPU": 3,
    "Cat Jobs": 4,
    "Sniper the Cat": 5,
    "5K XP": 10,
    "10K XP": 11,
    "30K XP": 12,
    "50K XP": 13,
    "100K XP": 14,
    "200K XP": 15,
    "500K XP": 16,
    "1M XP": 17,
    "Purple Catfruit Seed": 30,
    "Red Catfruit Seed": 31,
    "Blue Catfruit Seed": 32,
    "Green Catfruit Seed": 33,
    "Yellow Catfruit Seed": 34,
    "Purple Catfruit": 35,
    "Red Catfruit": 36,
    "Blue Catfruit": 37,
    "Green Catfruit": 38,
    "Yellow Catfruit": 39,
    "Epic Catfruit": 40,
    "Special Catseye": 50,
    "Rare Catseye": 51,
    "Super Rare Catseye": 52,
    "Uber Rare Catseye": 53,
    "Catamin A": 55,
    "Catamin B": 56,
    "Catamin C": 57,
    "Dark Catseye": 58,
    "Cat Cannon Attack": 60,
    "Cat Cannon Charge": 62,
    "Worker Cat Rate": 63,
    "Worker Cat Wallet": 64,
    "Base Defense": 65,
    "Research": 66,
    "Accounting": 67,
    "Study": 68,
    "Cat Energy": 69,
}


@cache
def _normal_names(region: str) -> dict[str, str]:
    if region == DEFAULT_REGION:
        return {}

    items = load_items(region)["items"]
    names = {
        item: items[str(item_id)]
        for item, item_id in _NORMAL_ITEM_IDS.items()
        if items.get(str(item_id))
    }
    if "100K XP" in names:
        names["100K XP (β)"] = f"{names['100K XP']} (β)"

    english = {record["name"]: record["id"] for record in load_records(DEFAULT_REGION)}
    local = {record["id"]: record["name"] for record in load_records(region)}
    for cat in (*NORMAL_CATS, *LIL_CATS, "Superfeline"):
        name = local.get(english.get(cat))
        if name:
            names[cat] = name

    return names


def normal_names() -> dict[str, str]:
    """The normal-side items' names in the active version, keyed by the English names the
    pools spell them in - English itself keeps those."""
    return _normal_names(active_region())


def normal_banner_choices() -> list[dict]:
    """The normal-side banners, for the page's column toggles."""
    return [
        {"key": banner.key, "name": banner.name, "label": gettext(banner.name)}
        for banner in NORMAL_BANNERS
    ]


# What tells the two seekable capsules apart: whether Superfeline can drop yet (the
# Superfeline capsule's own name already says it).
_SEEK_NOTES = {"n": gettext_noop("Superfeline NOT unlocked")}


def normal_seek_pools() -> dict[str, dict]:
    """Every seekable banner's items as grouped picker options (value "pool:slot"),
    inlined into the page - the pools are a handful of constants, no fetch needed.
    Each group is labelled with its band's drop chance, and each banner carries the
    Superfeline note that tells the two capsules apart."""
    pools, names = {}, normal_names()
    for key in SEEKABLE_KEYS:
        banner = BANNERS_BY_KEY[key]
        groups = []
        for index, pool in enumerate(banner.pools):
            if not pool.items:
                continue

            groups.append(
                {
                    "label": gettext("%(rate)s%% band") % {"rate": f"{pool.rate / 100:g}"},
                    "options": [
                        {"value": f"{index}:{slot}", "label": names.get(item, item)}
                        for slot, item in enumerate(pool.items)
                    ],
                }
            )

        note = _SEEK_NOTES.get(key)
        pools[key] = {
            "name": gettext(banner.name),
            "note": gettext(note) if note else "",
            "groups": groups,
        }

    return pools


def normal_seek_banner(key: str) -> NormalBanner | None:
    """The banner a finder post names, if it's one the finder supports."""
    return BANNERS_BY_KEY.get(key) if key in SEEKABLE_KEYS else None


def build_normal_tracks(
    seed: int,
    keys: Iterable[str],
    count: int,
    last_item: str = "",
    marks: Mapping[tuple[int, str], Mapping[str, dict]] | None = None,
) -> dict:
    """One merged A/B table over the chosen normal banners, like build_tracks: each
    cell stacks each banner's item at that shared stream position, with the dupe
    branches the play chains realize. Each entry carries its own dice: the state after
    a clean roll is banner-independent, but the item it remembers for the dupe memory
    is that banner's.

    ``marks`` is a plan's highlighting: {(position, track): {banner key: step}},
    each step a plan pull at that cell - it lights the machine's entry (the dupe
    branch when the step arrived as a reroll) and gilds collected targets."""
    banners = [BANNERS_BY_KEY[key] for key in keys if key in BANNERS_BY_KEY]
    if not banners:
        return {"legend": [], "rows": []}

    marks = marks or {}
    # Cat items get their catalogue id and form names, so the page's form/icon picker
    # reaches them exactly like the rare tracks' cells. Items show by the version's own
    # names; the English ones stay the item's identity (the dupe memory posts them).
    names = normal_names()
    catalogue = units_by_name()
    units = {item: catalogue[label] for item, label in _normal_labels(names) if label in catalogue}
    columns = []
    for tag, banner in enumerate(banners, start=1):
        rolls = roll_normal(seed, banner, count, last_item=last_item)
        columns.append(
            {
                "tag": tag,
                "key": banner.key,
                "name": gettext(banner.name),
                "pulls": {(p.position, p.track): p for p in rolls.pulls},
                "rerolls": {(p.position, p.track): p for p in rolls.rerolls if p.realized},
            }
        )

    def entries(position: int, track: str) -> list[dict]:
        cells = []
        for column in columns:
            pull = column["pulls"][(position, track)]
            mark = marks.get((position, track), {}).get(column["key"])
            alt = None
            reroll = column["rerolls"].get((position, track))
            if reroll is not None:
                to_pos, to_track = landing(position, track, reroll.steps)
                unit = units.get(reroll.item)
                alt = {
                    "item": reroll.item,
                    "label": names.get(reroll.item, reroll.item),
                    "seed": reroll.seed,
                    "to": f"{to_pos}{to_track}",
                    "unit": unit is not None,
                    "uid": unit and unit[0],
                    "forms": "|".join(unit[1]) if unit else "",
                    "target": bool(mark and mark["dupe"] and mark["target"]),
                }

            unit = units.get(pull.item)
            cells.append(
                {
                    "tag": column["tag"],
                    "item": pull.item,
                    "label": names.get(pull.item, pull.item),
                    "seed": pull.seed,
                    "pool": pull.pool,
                    "upgrade": pull.item in UPGRADES,
                    "dark": pull.item == "Dark Catseye",
                    "unit": unit is not None,
                    "uid": unit and unit[0],
                    "forms": "|".join(unit[1]) if unit else "",
                    "on_path": mark is not None,
                    "step": mark and mark.get("step"),
                    "target": bool(mark and not mark["dupe"] and mark["target"]),
                    "alt": alt,
                }
            )

        return cells

    rows = [
        {"pos": position, "a": entries(position, "A"), "b": entries(position, "B")}
        for position in range(1, count + 1)
    ]

    return {
        "legend": [{"tag": column["tag"], "name": column["name"]} for column in columns],
        "rows": rows,
    }


_NORMAL_CURRENCY = {"lt": "Lucky Ticket", "ltg": "Lucky Ticket G"}

# A plan step holds at most this many pulls, so a long run on one machine reads as
# trackable 10-pull steps (88 pulls: eight of 10, then one of 8).
_NORMAL_STEP_PULLS = 10

# How many of a normal-side currency, worded per currency (it reads "3 Lucky Tickets").
_NORMAL_COUNTS = {
    "Normal Cat Ticket": ngettext_lazy("%(n)s Normal Cat Ticket", "%(n)s Normal Cat Tickets", "n"),
    "Lucky Ticket": ngettext_lazy("%(n)s Lucky Ticket", "%(n)s Lucky Tickets", "n"),
    "Lucky Ticket G": ngettext_lazy("%(n)s Lucky Ticket G", "%(n)s Lucky Ticket Gs", "n"),
}


def _normal_count(currency: str, n: int) -> str:
    return _NORMAL_COUNTS[currency] % {"n": n}


def _normal_labels(names: Mapping[str, str]) -> list[tuple[str, str]]:
    """Every normal-side item as (its English name, the name this version shows)."""
    items = {item for banner in NORMAL_BANNERS for pool in banner.pools for item in pool.items}
    return [(item, names.get(item, item)) for item in items]


def normal_target_label(label: str) -> str:
    """A plan target's label as the page shows it: a preset's in the interface language,
    one item's by the version's name for it."""
    names = normal_names()
    return names[label] if label in names else gettext(label)


def normal_request(
    op: str,
    seed: int,
    keys: Iterable[str],
    count: int,
    last_item: str = "",
    *,
    label: str = "",
    targets: Iterable[str] = (),
    budgets: Iterable[tuple[int, Iterable[str]]] = (),
    optional: Iterable[str] = (),
) -> dict:
    """The Normal Capsules page as an engine request: ``op`` "normal_tracks" is the
    merged table over the machines ``keys`` (build_normal_tracks), "normal_plan" the path
    planner over them (build_normal_plan, with its ``label``/``targets``, the currency
    ``budgets`` as (rolls, machine keys fed) pairs, and the ``optional`` machines its table
    shows only when the plan pulls them). Machines are items in one name
    table, each with its bands' rates, pools and reroll flags."""
    banners = [BANNERS_BY_KEY[key] for key in keys if key in BANNERS_BY_KEY]
    table = _NameTable([])
    request = {
        "op": op,
        "names": table.names,
        "seed": seed,
        "count": count,
        "last_cat": last_item,
        "text": engine_text(),
        "banners": [
            {
                "key": banner.key,
                "name": gettext(banner.name),
                "rates": [pool.rate for pool in banner.pools],
                "pools": [table.ids(pool.items) for pool in banner.pools],
                "reroll": [pool.reroll for pool in banner.pools],
                "currency": _NORMAL_CURRENCY.get(banner.key, "Normal Cat Ticket"),
            }
            for banner in banners
        ],
    }
    index = {banner.key: i for i, banner in enumerate(banners)}
    plan = None
    if op == "normal_plan":
        plan = {
            "label": normal_target_label(label),
            "targets": table.ids(sorted(targets)),
            "budgets": [
                [count, [index[key] for key in fed if key in index]] for count, fed in budgets
            ],
            "optional": [index[key] for key in optional if key in index],
        }
    # Cat items get their catalogue id and form names, so the page's form/icon picker
    # reaches them exactly like the rare tracks' cells.
    names = normal_names()
    units = {name: (uid, "|".join(forms)) for name, (uid, forms) in units_by_name().items()}
    labels = [names.get(name, name) for name in table.names]
    request["normal"] = {
        "units": [units.get(label) for label in labels],
        "labels": labels,
        "upgrades": [table.index[name] for name in UPGRADES if name in table.index],
        "plan": plan,
    }

    return request


# Which stash pays for the walking pulls between targets, as the stashes dearest first.
# "lucky" keeps the Normal Cat Tickets - the only ones that roll the Catseye machine -
# and walks on lucky tickets; "normal" keeps the lucky tickets for their own drops.
NORMAL_MOVES = {
    "lucky": ("normal", "luckyg", "lucky"),
    "normal": ("luckyg", "lucky", "normal"),
}


def normal_budgets(
    machines: Iterable[str], tickets: Mapping[str, int], moves: str = "lucky"
) -> list:
    """The currency budgets a plan searches with (as build_normal_plan builds them),
    dearest first: one pool of Normal Cat Tickets feeding every live ticket machine,
    and each lucky machine its own - whenever you hold its tickets, shown or not."""
    live = [key for key in machines if key in BANNERS_BY_KEY]
    fed = {"normal": [key for key in live if key in CHEAP_KEYS], "lucky": ["lt"], "luckyg": ["ltg"]}
    return [
        (tickets[kind], fed[kind])
        for kind in NORMAL_MOVES.get(moves, NORMAL_MOVES["lucky"])
        if tickets.get(kind, 0) > 0 and fed[kind]
    ]


# The plan's target picker: what to chase on the normal-side machines. Dark
# Catseyes head the list - the rarest, most valuable drop there is - the rest are
# the classic farming goals (upgrades merge 5-into-a-rare-ticket, cat dupes sell
# for NP/XP). A "item:<name>" value chases one specific item instead.
NORMAL_TARGET_PRESETS = {
    "dark": (gettext_noop("Dark Catseyes"), frozenset({"Dark Catseye"})),
    "upgrades": (gettext_noop("Upgrades (5 merge into a Rare Ticket)"), frozenset(UPGRADES)),
    "cats": (gettext_noop("Basic cats (NP/XP fodder)"), frozenset(NORMAL_CATS) | {"Superfeline"}),
    "lil": (gettext_noop("Li'l cats"), frozenset(LIL_CATS)),
}


def normal_plan_targets(value: str) -> tuple[str, frozenset[str]] | None:
    """The target set a plan post names: a preset key, or "item:<name>" for one
    specific item; None when it names nothing rollable."""
    preset = NORMAL_TARGET_PRESETS.get(value)
    if preset is not None:
        return preset

    _, _, name = value.partition("item:")
    if value.startswith("item:") and any(
        name in pool.items for banner in NORMAL_BANNERS for pool in banner.pools
    ):
        return (name, frozenset({name}))

    return None


def normal_item_options() -> list[tuple[str, str]]:
    """Every distinct item the machines deal, for the plan's specific-item picker: the
    item's own name (what a plan post names) and the name this version shows."""
    items = {item for banner in NORMAL_BANNERS for pool in banner.pools for item in pool.items}
    names = normal_names()

    return sorted(((item, names.get(item, item)) for item in items), key=lambda pair: pair[1])


def build_normal_plan(
    seed: int,
    machines: Iterable[str],
    tickets: Mapping[str, int],
    target: str,
    count: int,
    last_item: str = "",
    moves: str = "lucky",
) -> dict | None:
    """Run the normal-side path planner and shape its result for the fragment:
    the merged legs (consecutive pulls on one machine), the spend summary, and the
    tracks table with the path lit. None when the target names nothing.

    ``machines`` are the machines live for the player (the page's checked
    columns); ``tickets`` the currency counts - "normal" (Normal Cat Tickets,
    feeding the plain capsule and the Catfruit/Catseye machines alike), "lucky"
    and "luckyg"; ``moves`` the stash the walking pulls come out of (NORMAL_MOVES).
    Normal Cat Tickets only enter the search when a machine they feed is live."""
    resolved = normal_plan_targets(target)
    if resolved is None:
        return None

    live = [key for key in machines if key in BANNERS_BY_KEY]
    budgets = normal_budgets(live, tickets, moves)

    label, targets = resolved
    plan = plan_normal(seed, budgets, targets, last_item=last_item)

    # One pass builds the merged legs (consecutive pulls on one machine, up to
    # _NORMAL_STEP_PULLS each) and the track marks together, so each lit cell carries
    # the step (leg) number it belongs to and the step list and track can be walked in
    # lockstep.
    names = normal_names()
    marks: dict[tuple[int, str], dict[str, dict]] = {}
    legs = []
    for step in plan.steps:
        if legs and legs[-1]["key"] == step.machine and len(legs[-1]["pulls"]) < _NORMAL_STEP_PULLS:
            n = legs[-1]["n"]
        else:
            n = len(legs) + 1
            legs.append(
                {
                    "n": n,
                    "key": step.machine,
                    "name": gettext(BANNERS_BY_KEY[step.machine].name),
                    "cheap": step.machine in CHEAP_KEYS,
                    "currency": (
                        "Normal Cat Ticket"
                        if step.machine in CHEAP_KEYS
                        else "Lucky Ticket G"
                        if step.machine == "ltg"
                        else "Lucky Ticket"
                    ),
                    "pulls": [],
                }
            )
        marks.setdefault((step.position, step.track), {})[step.machine] = {
            "dupe": step.dupe,
            "target": step.target,
            "step": n,
        }
        legs[-1]["pulls"].append(
            {
                "item": step.item,
                "label": names.get(step.item, step.item),
                "cell": f"{step.position}{step.track}",
                "dupe": step.dupe,
                "target": step.target,
                "dark": step.item == "Dark Catseye",
            }
        )

    for leg in legs:
        leg["targets"] = [pull for pull in leg["pulls"] if pull["target"]]
        pulls = len(leg["pulls"])
        leg["kind_text"] = ngettext("%(n)s&times; pull", "%(n)s&times; pulls", pulls) % {"n": pulls}
        leg["cost_text"] = _normal_count(leg["currency"], pulls)

    # The table shows the live machines and any lucky one the plan pulls, reaching at
    # least the plan's furthest cell.
    keys = [
        banner.key for banner in NORMAL_BANNERS if banner.key in live or banner.key in plan.spent
    ]
    rows = max((step.position for step in plan.steps), default=0)
    track = build_normal_tracks(seed, keys, max(count, rows + 2), last_item, marks=marks)

    # The haul line talks currencies, not machines: one Normal Cat Ticket pool
    # covers however many machines it fed. ``kind`` is the page's budget field for it.
    currencies = [
        (
            "normal",
            "Normal Cat Ticket",
            sum(n for key, n in plan.spent.items() if key in CHEAP_KEYS),
        ),
        ("lucky", "Lucky Ticket", plan.spent.get("lt", 0)),
        ("luckyg", "Lucky Ticket G", plan.spent.get("ltg", 0)),
    ]
    spent = [
        {"kind": kind, "name": name, "rolls": n, "text": _normal_count(name, n)}
        for kind, name, n in currencies
        if n
    ]

    return {
        "label": normal_target_label(label),
        "hits": plan.hits,
        "legs": legs,
        "spent": spent,
        "seed_after": plan.seed_after,
        "last_item": plan.last_item,
        "track": track,
    }
