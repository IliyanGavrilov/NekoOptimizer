import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from neko import region
from neko.gachadata import GachaEventRow
from neko.graph import build_graphs
from neko.models import BannerRolls, Leg, Path, Pull, Rarity, TrackPull
from neko.search import Multi
from neko.subsets import SubsetPlan
from planner.models import Banner, Cat, Unit
from planner.services import (
    ADDONS_LABEL,
    REGULARS_LABEL,
    WIKI_BASE,
    PickerRow,
    Run,
    TrackMarks,
    _pos_label,
    announced_through,
    banner_currencies,
    banner_titles,
    build_tracks,
    cat_carriers,
    collection_sections,
    combo_filter_groups,
    cost_label,
    dictionary_sections,
    equivalent_banners,
    find_cats,
    guide_pages,
    newly_added_ubers,
    picker_groups,
    plan_highlight,
    plan_landing,
    plan_seed,
    plan_shared,
    plan_summary,
    read_guide,
    run_debuts,
    run_pills,
    run_rates,
    series_names,
    set_sections,
    subset_plan,
    subset_solutions,
    tier_badges,
    tier_list_doc,
    tier_list_index,
    tier_list_rows,
    time_left,
    trace_marks,
    unit_facets,
    unit_stats,
    wiki_unit_url,
    wiki_url,
    wishlist_runs,
)

U = Rarity.UBER_SUPER_RARE
R = Rarity.RARE
L = Rarity.LEGEND_RARE


def test_banner_currencies_classifies_platinum_and_legend():
    names = ["Platinum Capsules", "Legend Capsules", "Epicfest"]
    assert banner_currencies(names) == {
        "Platinum Capsules": "platinum",
        "Legend Capsules": "legend",
    }


def test_banner_currencies_matches_the_real_capsule_run_names():
    names = [
        "Get an Uber Rare Cat!! 100% Uber drop Rate in the PLATINUM CAPSULES!",
        "Get a Guaranteed Uber or Legend Rare from the Legend Capsules!",
    ]
    assert banner_currencies(names) == {names[0]: "platinum", names[1]: "legend"}


def test_banner_currencies_matches_the_other_versions_capsule_names():
    names = [
        "超激レアのキャラクターが必ず１体手に入る「プラチナガチャ」！",
        "必定可以獲得1隻以上超激稀有角色的「傳說轉蛋」！",
        "울트라 슈퍼 레어 캐릭터 100% 획득 가능! ★플래티넘 뽑기★",
    ]
    assert banner_currencies(names) == {
        names[0]: "platinum",
        names[1]: "legend",
        names[2]: "platinum",
    }


def test_banner_currencies_ignores_banners_that_merely_mention_legend():
    # Collabs/fests name a "Limited Legend" or "Legend Rare drop rate" but roll on
    # catfood like any banner - they must not be treated as scarce-ticket capsules.
    names = [
        "EVANGELION Collab Capsules with a Limited Legend and Mass Production EVA!",
        "Increased Uber and Legend Rare drop rate! 90M DL Special Capsules!",
        "Double the Uber / Legend chances! ★ Glorious gods of the Cat pantheon!",
    ]
    assert banner_currencies(names) == {}


def test_collection_sections_orders_rarities_cheapest_to_rarest():
    units = [Unit(rarity=r) for r in ("Uber Super Rare", "Special", "Normal")]
    assert [r for r, _ in collection_sections(units)] == ["Normal", "Special", "Uber Super Rare"]


def test_collection_sections_puts_blank_rarity_under_unknown_last():
    units = [Unit(rarity=""), Unit(rarity="Legend Rare")]
    assert [r for r, _ in collection_sections(units)] == ["Legend Rare", "Unknown"]


def test_dictionary_sections_follow_the_guide_order_within_a_rarity():
    units = [Unit(unit_id=n, rarity="Normal") for n in (0, 1, 2)]
    sections = dictionary_sections(units, [2, 0, 1])
    assert [unit.unit_id for unit in sections[0][1]] == [2, 0, 1]


def test_dictionary_sections_trail_unlisted_units_in_id_order():
    units = [Unit(unit_id=n, rarity="Rare") for n in (5, 3, 9)]
    sections = dictionary_sections(units, [9])
    assert [unit.unit_id for unit in sections[0][1]] == [9, 3, 5]


def _form(**overrides):
    return {"targets": [], "abilities": [], "immune": [], "area": False, **overrides}


def _facets(forms, combos=(), talents=None):
    stats = {"units": [{"id": 0, "forms": forms}]}
    return unit_facets(stats, {"combos": list(combos)}, talents or {})[0]


def test_facets_union_targets_over_forms():
    facet = _facets([_form(targets=["Red"]), _form(targets=["Alien", "Red"])])
    assert facet["t"] == ["Alien", "Red"]


def test_facets_carry_both_attack_types_when_forms_differ():
    facet = _facets([_form(), _form(area=True)])
    assert facet["a"] == ["area", "single"]


def test_facets_collect_combo_effects_without_duplicates():
    combos = [
        {"effect": 5, "units": [[0, 0], [1, 0]]},
        {"effect": 5, "units": [[0, 1]]},
        {"effect": 9, "units": [[0, 0]]},
    ]
    assert _facets([_form()], combos)["c"] == [5, 9]


def test_facets_ignore_combos_of_unknown_units():
    assert _facets([_form()], [{"effect": 5, "units": [[7, 0]]}])["c"] == []


def test_facets_flag_talents_from_string_keys():
    facet = _facets([_form()], talents={"0": [{"ultra": False}, {"ultra": True}]})
    assert (facet["n"], facet["u"]) == (True, True)


_COMBO_DOC = {"effects": ["A", "B", "C", "D"], "categories": [[0, 1], [3]]}


def test_combo_groups_follow_the_games_categories_with_labels():
    assert combo_filter_groups(_COMBO_DOC)[0] == ("Units", [(0, "A"), (1, "B")])


def test_combo_groups_append_unlisted_effects_under_other():
    assert combo_filter_groups(_COMBO_DOC)[-1] == ("Other", [(2, "C")])


def _dated_banner(name, start, end):
    banner = Banner.objects.create(name=name, start=start, end=end)
    cat = Cat.objects.create(name=f"{name} cat")
    cat.banners.add(banner)
    return cat


def _uber(unit_id, set_name=""):
    return Unit(unit_id=unit_id, name=f"U{unit_id}", rarity="Uber Super Rare", set_name=set_name)


def test_set_sections_orders_named_sets_by_dictionary_position():
    zeus = _uber(257, set_name="The Almighties")
    luga = _uber(34, set_name="Tales of the Nekoluga")
    sections = set_sections([zeus, luga], events=[], pools={}, series={})
    assert [label for label, _ in sections] == ["Tales of the Nekoluga", "The Almighties"]


def test_set_sections_subdivides_a_set_by_rarity():
    ice = _uber(42, set_name="The Dynamites")
    pogo = Unit(unit_id=43, name="Pogo", rarity="Rare", set_name="The Dynamites")
    (section,) = set_sections([ice, pogo], events=[], pools={}, series={})
    assert section == ("The Dynamites", [("Rare", [pogo]), ("Uber Super Rare", [ice])])


def test_set_sections_homes_a_collab_unit_to_its_smallest_pool():
    sonic = _uber(700)
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Sonic collab!"),
        _run(date(2026, 2, 1), date(2026, 2, 5), 2, "Umbrella capsules"),
    ]
    pools = {1: [700, 701], 2: list(range(690, 790))}
    sections = set_sections([sonic], events, pools, {1: 10, 2: 11})
    assert [label for label, _ in sections] == ["Sonic collab!"]


def test_set_sections_lists_a_rerun_series_once_under_its_latest_text():
    miku = _uber(650)
    events = [
        _run(date(2025, 1, 1), date(2025, 1, 5), 1, "Miku is back!"),
        _run(date(2026, 1, 1), date(2026, 1, 5), 2, "Miku returns again!"),
    ]
    sections = set_sections([miku], events, {1: [650], 2: [650]}, {1: 7, 2: 7})
    assert [label for label, _ in sections] == ["Miku returns again!"]


def test_set_sections_puts_shared_pool_cats_under_regulars():
    rover = Unit(unit_id=50, name="Rover Cat", rarity="Rare")
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), i, f"Set {i}") for i in range(1, 6)]
    sections = set_sections(
        [rover], events, {i: [50] for i in range(1, 6)}, {i: i for i in range(1, 6)}
    )
    assert [label for label, _ in sections] == [REGULARS_LABEL]


def test_set_sections_leaves_non_gacha_units_out():
    moneko = Unit(unit_id=900, name="Moneko", rarity="Special")
    assert set_sections([moneko], events=[], pools={}, series={}) == []


def test_set_sections_homes_an_unnamed_legend_with_its_set():
    dyna = [_uber(42, "The Dynamites"), _uber(43, "The Dynamites")]
    vaji = [_uber(71, "Vajiras"), _uber(72, "Vajiras")]
    legend = Unit(unit_id=600, name="Dyna Legend", rarity="Legend Rare")
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Dynamites are back!"),
        _run(date(2026, 2, 1), date(2026, 2, 5), 2, "UBERFEST!"),
    ]
    pools = {1: [42, 43, 600], 2: [42, 43, 71, 72, 600]}
    sections = set_sections([*dyna, *vaji, legend], events, pools, {1: 1, 2: 19})
    assert ("Legend Rare", [legend]) in dict(sections)["The Dynamites"]


def test_set_sections_leads_with_the_regulars():
    rover = Unit(unit_id=50, name="Rover Cat", rarity="Rare")
    ice = _uber(42, "The Dynamites")
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), i, f"Set {i}") for i in range(1, 6)]
    pools = {i: [50, 42] for i in range(1, 6)}
    sections = set_sections([rover, ice], events, pools, {i: i for i in range(1, 6)})
    assert [label for label, _ in sections] == [REGULARS_LABEL, "The Dynamites"]


def test_set_sections_splits_shared_cats_missing_from_most_banners_into_addons():
    rover = Unit(unit_id=50, name="Rover Cat", rarity="Rare")
    neneko = Unit(unit_id=60, name="Neneko", rarity="Super Rare")
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), i, f"Set {i}") for i in range(1, 11)]
    pools = {i: [50, 60] if i <= 4 else [50] for i in range(1, 11)}
    sections = set_sections([rover, neneko], events, pools, {i: i for i in range(1, 11)})
    assert [label for label, _ in sections] == [REGULARS_LABEL, ADDONS_LABEL]
    assert dict(sections)[ADDONS_LABEL] == [("Super Rare", [neneko])]


def _fest_fixture():
    dyna = [_uber(100, "The Dynamites"), _uber(101, "The Dynamites")]
    uf = [_uber(200, "UBER FEST"), _uber(201, "UBER FEST")]
    ef = [_uber(300, "EPICFEST"), _uber(301, "EPICFEST")]
    izanagi = Unit(unit_id=600, name="Izanagi", rarity="Legend Rare")
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Dynamites!"),
        _run(date(2026, 2, 1), date(2026, 2, 5), 2, "Uberfest!"),
        _run(date(2026, 3, 1), date(2026, 3, 5), 3, "Epicfest!"),
        _run(date(2026, 4, 1), date(2026, 4, 5), 4, "Superfest!"),
    ]
    pools = {
        1: [100, 101],
        2: [100, 101, 200, 201, 600],
        3: [100, 101, 300, 301],
        4: [100, 101, 200, 201, 300, 301, 600],
    }
    series = {1: 1, 2: 19, 3: 27, 4: 42}
    return [*dyna, *uf, *ef, izanagi], events, pools, series


def test_set_sections_lists_a_fest_exclusive_on_every_fest_that_carries_it():
    units, events, pools, series = _fest_fixture()
    sections = dict(set_sections(units, events, pools, series))
    assert REGULARS_LABEL not in sections
    izanagi = units[-1]
    assert ("Legend Rare", [izanagi]) in sections["UBERFEST"]
    assert ("Legend Rare", [izanagi]) in sections["SUPERFEST"]
    assert ("Legend Rare", [izanagi]) not in sections["EPICFEST"]


def test_set_sections_bundles_covered_sets_but_not_the_general_uber_pool():
    units, events, pools, series = _fest_fixture()
    sections = dict(set_sections(units, events, pools, series))
    superfest = [u.name for _, bin in sections["SUPERFEST"] for u in bin]
    assert superfest == ["U200", "U201", "U300", "U301", "Izanagi"]
    assert [u.name for _, bin in sections["The Dynamites"] for u in bin] == ["U100", "U101"]


def test_set_sections_lists_the_standard_legends_on_legend_rate_fests():
    dyna = [_uber(100, "The Dynamites"), _uber(101, "The Dynamites")]
    vaji = [_uber(110, "Vajiras"), _uber(111, "Vajiras")]
    legends = [
        Unit(unit_id=700, name="Musashi", rarity="Legend Rare"),
        Unit(unit_id=701, name="Jeanne", rarity="Legend Rare"),
    ]
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Dynamites!"),
        _run(date(2026, 2, 1), date(2026, 2, 5), 2, "Vajiras!"),
        _run(date(2026, 3, 1), date(2026, 3, 5), 3, "Royal Fest!"),
    ]
    pools = {1: [100, 101, 700], 2: [110, 111, 701], 3: [100, 110, 700, 701]}
    sections = dict(set_sections([*dyna, *vaji, *legends], events, pools, {1: 1, 2: 2, 3: 50}))
    assert ("Legend Rare", legends) in sections["RoyalFest"]
    assert ("Legend Rare", [legends[0]]) in sections["The Dynamites"]


def test_series_names_pick_each_sets_smallest_carrier():
    dyna = [_uber(42, "The Dynamites"), _uber(43, "The Dynamites")]
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Dynamites!"),
        _run(date(2026, 2, 1), date(2026, 2, 5), 2, "UBERFEST!"),
    ]
    pools = {1: [42, 43], 2: [42, 43, 71, 72]}
    names = series_names(dyna, events, pools, {1: 1, 2: 19}, tickets={})
    assert names == {1: "The Dynamites", 19: "UBERFEST"}


def test_series_names_skip_a_run_whose_pool_has_not_shipped():
    dyna = [_uber(42, "The Dynamites"), _uber(43, "The Dynamites")]
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 1, "Dynamites!"),
        _run(date(2026, 3, 1), date(2026, 3, 5), 9, "Dynamites!"),
    ]
    names = series_names(dyna, events, {1: [42, 43]}, {1: 1, 9: 1}, tickets={})
    assert names == {1: "The Dynamites"}


def test_series_names_label_the_fests():
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), 7, "Lone Moon Lunos added!")]
    assert series_names([], events, {7: [500]}, {7: 42}, tickets={}) == {42: "SUPERFEST"}


def test_series_names_label_ticket_gachas():
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), 953, "Get an Uber Rare Cat!!")]
    names = series_names([], events, {953: [500]}, {953: 21}, tickets={953: 29})
    assert names == {21: "Platinum Capsules"}


@pytest.mark.django_db
def test_banner_titles_map_pools_to_series_names():
    Unit.objects.create(
        unit_id=42, name="Ice Cat", rarity="Uber Super Rare", set_name="The Dynamites"
    )
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), 7, "Dynamites!")]
    titles = banner_titles(events=events, pools={7: [42]}, series={7: 1}, tickets={}, official={})
    assert titles == {7: "The Dynamites"}


@pytest.mark.django_db
def test_banner_titles_fall_back_to_the_official_title():
    events = [_run(date(2026, 11, 2), date(2026, 11, 16), 1080, "Featuring Ryuichi! Tap banner!")]
    official = {1080: "River City Cat Clash: Dark Team"}
    titles = banner_titles(
        events=events, pools={1080: [42]}, series={}, tickets={}, official=official
    )
    assert titles == official


@pytest.mark.django_db
def test_banner_titles_prefer_the_set_name_to_the_official_title():
    Unit.objects.create(
        unit_id=42, name="Ice Cat", rarity="Uber Super Rare", set_name="The Dynamites"
    )
    events = [_run(date(2026, 1, 1), date(2026, 1, 5), 7, "Dynamites!")]
    official = {7: "The Dynamites Rare Cat Capsule Event"}
    titles = banner_titles(
        events=events, pools={7: [42]}, series={7: 1}, tickets={}, official=official
    )
    assert titles == {7: "The Dynamites"}


@pytest.mark.django_db
def test_picker_groups_titles_rows_from_their_pool():
    today = date(2026, 7, 3)
    events = [_run(date(2026, 6, 26), date(2026, 7, 10), 5, "Brave new adventurers join!")]
    groups = dict(picker_groups([], today=today, events=events, titles={5: "The Dynamites"}))
    assert [(r.name, r.title) for r in groups["Available now"]] == [
        ("Brave new adventurers join!", "The Dynamites")
    ]


@pytest.mark.parametrize(
    ("start", "end", "label"),
    [
        (date(2026, 10, 9), date(2026, 10, 16), "Oct 9 – Oct 16, 2026"),
        (date(2025, 12, 29), date(2026, 1, 1), "Dec 29, 2025 – Jan 1, 2026"),
        (date(2026, 7, 24), date(2030, 1, 1), "Since Jul 24, 2026"),
    ],
)
def test_run_label_prints_the_year_once_unless_the_run_crosses_new_year(start, end, label):
    assert Run(start, end).label == label


def _run(start, end, pool_id, name):
    return GachaEventRow(
        f"{start}_{pool_id}", name, start, end, pool_id, 7000, 2500, 500, 0, False, False
    )


@pytest.mark.django_db
def test_picker_groups_lists_each_scheduled_run_separately():
    today = date(2026, 7, 3)
    sentinel = date(2030, 1, 1)
    events = [
        _run(date(2026, 4, 24), sentinel, 1, "Platinum"),
        _run(date(2026, 7, 11), sentinel, 2, "Platinum"),
        _run(date(2026, 6, 26), date(2026, 7, 3), 3, "Trixi"),
    ]
    cat = Cat.objects.create(name="Luno", rarity="Uber Super Rare")
    cat.banners.add(Banner.objects.create(name="Platinum"))
    groups = dict(picker_groups(Cat.objects.all(), today=today, events=events))
    now = [(r.name, r.dates) for r in groups["Available now"]]
    assert now == [
        ("Platinum", (date(2026, 4, 24), date(2026, 7, 11))),
        ("Trixi", (date(2026, 6, 26), date(2026, 7, 3))),
    ]
    upcoming = [(r.name, r.dates) for r in groups["Upcoming"]]
    assert upcoming == [("Platinum", (date(2026, 7, 11), sentinel))]
    assert groups["Available now"][0][3] == [("Uber Super Rare", [cat])]
    assert groups["Upcoming"][0][3] == [("Uber Super Rare", [cat])]


@pytest.mark.django_db
def test_picker_groups_keeps_unscheduled_past_banners_db_dated():
    today = date(2026, 7, 3)
    _dated_banner("OldFest", date(2026, 5, 1), date(2026, 5, 4))
    groups = dict(picker_groups(Cat.objects.all(), today=today, events=[]))
    assert [(r.name, r.dates) for r in groups["Past"]] == [
        ("OldFest", (date(2026, 5, 1), date(2026, 5, 4)))
    ]


@pytest.mark.django_db
def test_picker_groups_lists_every_past_rerun_by_its_own_pool():
    today = date(2026, 7, 3)
    events = [
        _run(date(2026, 2, 1), date(2026, 2, 5), 1, "Fest"),
        _run(date(2026, 5, 1), date(2026, 5, 5), 2, "Fest"),
    ]
    cat = Cat.objects.create(name="Bahamut", rarity="Uber Super Rare")
    cat.banners.add(Banner.objects.create(name="Fest"))
    groups = dict(picker_groups(Cat.objects.all(), today=today, events=events))
    assert [(r.name, r.dates) for r in groups["Past"]] == [
        ("Fest", (date(2026, 5, 1), date(2026, 5, 5))),
        ("Fest", (date(2026, 2, 1), date(2026, 2, 5))),
    ]
    newest, oldest = groups["Past"]
    assert (newest.rarities, newest.pool) == ([], 2)
    assert (oldest.rarities, oldest.pool) == ([], 1)


def test_equivalent_banners_groups_identical_roll_sequences():
    same = [TrackPull(1, "A", "Bahamut", Rarity.UBER_SUPER_RARE)]
    other = [TrackPull(1, "A", "Kasli", Rarity.UBER_SUPER_RARE)]
    banners = {
        "A": BannerRolls(same, []),
        "B": BannerRolls(same, []),
        "C": BannerRolls(other, []),
    }
    equivalent = equivalent_banners(banners)
    assert sorted(equivalent["A"]) == ["A", "B"]
    assert equivalent["C"] == ["C"]


@pytest.mark.parametrize(
    "tickets,catfood,expected",
    [
        (11, 0, "11 tickets"),
        (1, 0, "1 ticket"),
        (0, 1500, "1500 catfood"),
        (1, 900, "1 ticket + 900 catfood"),
        (0, 0, "free"),
    ],
)
def test_cost_label_spells_out_both_currencies(tickets, catfood, expected):
    assert cost_label(tickets, catfood) == expected


@pytest.mark.parametrize(
    "tickets,catfood,platinum,legend,expected",
    [
        (0, 0, 1, 0, "1 platinum ticket"),
        (0, 0, 0, 2, "2 legend tickets"),
        (0, 0, 3, 1, "3 platinum tickets + 1 legend ticket"),
        (2, 300, 1, 1, "2 tickets + 1 platinum ticket + 1 legend ticket + 300 catfood"),
    ],
)
def test_cost_label_spells_out_capsule_tickets(tickets, catfood, platinum, legend, expected):
    assert cost_label(tickets, catfood, platinum, legend) == expected


def test_build_tracks_merges_equivalent_banners_into_one_legend_entry():
    pulls = [TrackPull(1, "A", "Bahamut", U)]
    track = build_tracks({"X": pulls, "Y": pulls}, {}, {"X": ["X", "Y"], "Y": ["X", "Y"]})
    assert len(track["legend"]) == 1


def test_build_tracks_tags_a_capsule_banner_with_its_currency():
    pulls = [TrackPull(1, "A", "Bahamut", U)]
    track = build_tracks(
        {"Platinum Capsules": pulls, "X": pulls},
        {},
        {},
        currencies={"Platinum Capsules": "platinum"},
    )
    tagged = {entry["names"][0]: entry["currency"] for entry in track["legend"]}
    assert tagged == {"Platinum Capsules": "platinum", "X": ""}


def _gacha_event(name, start, pool_id):
    return GachaEventRow(name, name, start, start, pool_id, 7, 2, 1, 0, False, False)


def test_newly_added_ubers_are_the_ubers_debuting_with_a_banner_run():
    # "Late Uber" premieres on the March festival; the June banner picks it up too,
    # but only its own first-ever uber counts as new there.
    events = [
        _gacha_event("base", date(2025, 1, 1), 10),
        _gacha_event("fest", date(2025, 3, 1), 20),
        _gacha_event("rerun", date(2025, 6, 1), 11),
    ]
    pools = {10: [1], 20: [2], 11: [1, 2, 3]}
    units = {1: ("Base Uber", U.value), 2: ("Late Uber", U.value), 3: ("June Uber", U.value)}
    added = newly_added_ubers(events=events, pools=pools, units=units)
    assert added == {"base": {"Base Uber"}, "fest": {"Late Uber"}, "rerun": {"June Uber"}}


def test_run_debuts_name_every_rarity_a_run_brings_first_rarest_first():
    events = [
        _gacha_event("start", date(2024, 1, 1), 9),
        _gacha_event("base", date(2025, 1, 1), 10),
        _gacha_event("collab", date(2025, 3, 1), 11),
    ]
    pools = {9: [], 10: [1], 11: [1, 2, 3]}
    units = {1: ("Old Uber", U.value), 2: ("Collab Rare", "Rare"), 3: ("Collab Uber", U.value)}
    added = run_debuts(events=events, pools=pools, units=units)
    assert added == {"base": ["Old Uber"], "collab": ["Collab Uber", "Collab Rare"]}


def test_run_debuts_skip_the_first_year_of_history():
    # The history opens with an old uber and an old seasonal one coming round months
    # later: neither is new. A cat first seen past the first year is.
    events = [
        _gacha_event("first", date(2018, 6, 6), 10),
        _gacha_event("xmas", date(2018, 12, 10), 11),
        _gacha_event("debut", date(2019, 7, 1), 12),
    ]
    pools = {10: [1], 11: [2], 12: [3]}
    units = {1: ("Old Uber", U.value), 2: ("Xmas Uber", U.value), 3: ("New Uber", U.value)}
    added = run_debuts(events=events, pools=pools, units=units)
    assert added == {"debut": ["New Uber"]}


def test_run_debuts_skip_capsules_starting_the_same_day():
    start = date(2026, 10, 16)
    events = [
        _gacha_event("New unit Akane added!", start, 10),
        _gacha_event("Get an Uber Rare Cat!! PLATINUM CAPSULES!", start, 11),
    ]
    units = {1: ("Akane", U.value)}
    history = _gacha_event("start", date(2025, 1, 1), 9)
    added = run_debuts(events=[history, *events], pools={9: [], 10: [1], 11: [1]}, units=units)
    assert added == {"New unit Akane added!": ["Akane"]}


@pytest.mark.django_db
def test_picker_groups_call_out_a_live_runs_debuts():
    today = date(2026, 7, 3)
    events = [_run(date(2026, 6, 26), date(2026, 7, 10), 5, "Vornado added!")]
    debuts = {"2026-06-26_5": ["Vornado"]}
    groups = dict(picker_groups([], today=today, events=events, debuts=debuts))
    assert groups["Available now"][0][4] == ["Vornado"]


@pytest.mark.django_db
def test_picker_groups_keep_a_past_runs_debuts():
    today = date(2026, 8, 1)
    events = [_run(date(2026, 6, 26), date(2026, 7, 10), 5, "Vornado added!")]
    debuts = {"2026-06-26_5": ["Vornado"]}
    groups = dict(picker_groups([], today=today, events=events, debuts=debuts))
    assert groups["Past"][0][4] == ["Vornado"]


def test_newly_added_ubers_keys_a_rerun_name_by_its_latest_run():
    # The banner reruns under the same name with the same pool: its January debuts
    # must not resurface as "new" on the June run.
    events = [
        _gacha_event("fest", date(2025, 1, 1), 10),
        _gacha_event("fest", date(2025, 6, 1), 10),
    ]
    units = {1: ("Old Uber", U.value)}
    assert newly_added_ubers(events=events, pools={10: [1]}, units=units) == {}


def test_build_tracks_flags_an_uber_new_to_its_banner():
    pulls = [TrackPull(1, "A", "Added Uber", U)]
    debuts = {"X": {"Added Uber"}}
    cell = build_tracks({"X": pulls}, {}, {}, debuts=debuts)["rows"][0]["a"][0]
    assert cell["debut"] is True
    # Not flagged on a banner the uber isn't new to.
    assert build_tracks({"Y": pulls}, {}, {}, debuts=debuts)["rows"][0]["a"][0]["debut"] is False


def test_build_tracks_tags_a_cell_with_its_catalogue_unit_id():
    pulls = [TrackPull(1, "A", "Bahamut", U)]
    cell = build_tracks({"X": pulls}, {}, {}, unit_ids={"Bahamut": 25})["rows"][0]["a"][0]
    assert cell["uid"] == 25
    # A name with no catalogued unit (or no map at all) just falls back to text.
    assert build_tracks({"X": pulls}, {}, {})["rows"][0]["a"][0]["uid"] is None


def test_build_tracks_tags_a_cell_with_its_tier_badge():
    pulls = [TrackPull(1, "A", "Bahamut", U)]
    badge = {"tier": "SS", "up": None, "up_note": ""}
    tracks = build_tracks({"X": pulls}, {}, {}, unit_ids={"Bahamut": 25}, tiers={25: badge})
    cell = tracks["rows"][0]["a"][0]
    assert cell["tier"] == badge
    # An unranked or uncatalogued cat carries no badge.
    plain = build_tracks({"X": pulls}, {}, {}, unit_ids={"Bahamut": 25})
    assert plain["rows"][0]["a"][0]["tier"] is None


def test_build_tracks_renders_up_to_the_requested_row_count():
    pulls = [TrackPull(pos, track, "Bahamut", U) for pos in range(1, 151) for track in ("A", "B")]
    assert len(build_tracks({"X": pulls}, {}, {})["rows"]) == 100  # default cap
    assert len(build_tracks({"X": pulls}, {}, {}, rows=140)["rows"]) == 140


def test_build_tracks_stacks_each_banners_cat_in_one_cell():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Bahamut", U)],
        "Y": [TrackPull(1, "A", "Kasli", U)],
    }
    cell = build_tracks(banner_pulls, {}, {})["rows"][0]["a"]
    assert [e["cat"] for e in cell] == ["Bahamut", "Kasli"]


def test_build_tracks_places_each_roll_on_its_track():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(1, "B", "Kasli", U)]}
    row = build_tracks(banner_pulls, {}, {})["rows"][0]
    assert (row["a"][0]["cat"], row["b"][0]["cat"]) == ("Bahamut", "Kasli")


def test_build_tracks_flags_a_rare_dupe_switch():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    assert build_tracks(banner_pulls, rerolls, {})["rows"][1]["a"][0]["switch"] is True


def test_build_tracks_dupe_cell_reads_nominal_first():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    cell = build_tracks(banner_pulls, rerolls, {})["rows"][1]["a"][0]
    assert (cell["cat"], cell["switch"]) == ("Pogo", True)
    assert (cell["alt"]["cat"], cell["alt"]["to"]) == ("Jurassic Cat", "3B")


def test_build_tracks_no_branch_on_a_normal_pull():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    assert build_tracks(banner_pulls, {}, {})["rows"][0]["a"][0]["alt"] is None


def test_build_tracks_exposes_each_cells_seeds_for_the_details_view():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Bahamut", U, seed=222, rarity_seed=111),
            TrackPull(1, "B", "Kasli", U, seed=444, rarity_seed=333),
        ]
    }
    row = build_tracks(banner_pulls, {}, {})["rows"][0]
    assert row["a_details"] == {"rarity_seed": 111, "slot_seed": 222}
    assert row["b_details"] == {"rarity_seed": 333, "slot_seed": 444}


def test_build_tracks_a_track_dupe_branch_points_right_towards_b():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    assert build_tracks(banner_pulls, rerolls, {})["rows"][1]["a"][0]["alt"]["left"] is False


def test_build_tracks_b_track_dupe_branch_points_left_towards_a():
    banner_pulls = {"X": [TrackPull(1, "B", "Pogo", R), TrackPull(2, "B", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "B", "Jurassic Cat", R)]}
    assert build_tracks(banner_pulls, rerolls, {})["rows"][1]["b"][0]["alt"]["left"] is True


def test_build_tracks_shows_a_conditional_reroll_on_a_realized_bounce_cell():
    banner_pulls = {"X": [TrackPull(1, "A", "Aset", U), TrackPull(2, "A", "Onmyoji", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Pirate", R, seed=9, steps=1, realized=True)]}
    cell = build_tracks(banner_pulls, rerolls, {})["rows"][1]["a"][0]
    assert (cell["cat"], cell["switch"]) == ("Onmyoji", False)
    assert cell["alt"] == {"cat": "Pirate", "to": "3B", "left": False, "seed": 9, "target": False}


def test_build_tracks_keeps_unrealized_conditional_rerolls_quiet():
    banner_pulls = {"X": [TrackPull(1, "A", "Aset", U), TrackPull(2, "A", "Onmyoji", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Pirate", R, steps=1)]}
    assert build_tracks(banner_pulls, rerolls, {})["rows"][1]["a"][0]["alt"] is None


def test_build_tracks_switch_cell_keeps_both_branch_seeds():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R, seed=5)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R, seed=9, steps=1)]}
    row = build_tracks(banner_pulls, rerolls, {})["rows"][1]
    cell = row["a"][0]
    assert (cell["cat"], cell["switch"]) == ("Pogo", True)
    assert cell["alt"] == {
        "cat": "Jurassic Cat",
        "to": "3B",
        "left": False,
        "seed": 9,
        "target": False,
    }
    assert cell["seed"] == 5  # the clean line's own dice: the state after the clean pull


def test_build_tracks_guaranteed_entry_carries_its_after_seed():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Kasli", U, seed=42)]}
    track = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed)
    assert track["rows"][0]["ga"][0]["seed"] == 42


def test_build_tracks_highlights_the_path_and_target():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    marks = TrackMarks(path={"X": {0}}, targets={"X": {0: "Bahamut"}})
    track = build_tracks(banner_pulls, {}, {}, marks=marks)
    entry = track["rows"][0]["a"][0]
    assert (entry["on_path"], entry["target"]) == (True, True)


def test_build_tracks_target_pill_follows_the_dupe_branch():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    marks = TrackMarks(path={"X": {2}}, targets={"X": {2: "Jurassic Cat"}})
    track = build_tracks(banner_pulls, rerolls, {}, marks=marks)
    cell = track["rows"][1]["a"][0]
    assert (cell["target"], cell["alt"]["target"]) == (False, True)


def test_build_tracks_gilds_a_browse_target_across_all_its_cells():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(3, "A", "Bahamut", U)]}
    track = build_tracks(banner_pulls, {}, {}, target_names={"Bahamut"})
    # No plan, no marks: a searched cat gilds every cell it lands in, not just the first.
    assert track["rows"][0]["a"][0]["target"] is True
    assert track["rows"][2]["a"][0]["target"] is True
    # A cat you're not searching for stays plain.
    plain = build_tracks(banner_pulls, {}, {}, target_names={"Someone Else"})
    assert plain["rows"][0]["a"][0]["target"] is False


def test_build_tracks_gilds_a_browse_target_on_its_dupe_branch():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    cell = build_tracks(banner_pulls, rerolls, {}, target_names={"Jurassic Cat"})["rows"][1]["a"][0]
    # The clean roll (Pogo) isn't a target, but its dupe reroll (Jurassic Cat) is - gilded there.
    assert (cell["target"], cell["alt"]["target"]) == (False, True)


def test_build_tracks_future_uber_cell_shows_the_short_label():
    banner_pulls = {"X": [TrackPull(1, "A", "Future Uber 1 @ Epicfest", U)]}
    entry = build_tracks(banner_pulls, {}, {})["rows"][0]["a"][0]
    # The banner-qualified name is the identity; the cell shows just its number, worded as
    # "Future Uber 1" (its column already names the banner). A real cell carries none.
    assert (entry["future"], entry["future_n"]) == (True, "1")
    assert (
        "future_n"
        not in build_tracks({"X": [TrackPull(1, "A", "Bahamut", U)]}, {}, {})["rows"][0]["a"][0]
    )


def test_build_tracks_lists_added_future_ubers_as_toggle_chips():
    banner_pulls = {"Epicfest": [TrackPull(1, "A", "Bahamut", U)]}
    legend = build_tracks(banner_pulls, {}, {}, future={"Epicfest": 2})["legend"][0]
    # Each added future uber is a toggle chip: its number for the label, the banner-qualified
    # name (unique per banner) to search on.
    assert [(c["n"], c["name"]) for c in legend["future_chips"]] == [
        (1, "Future Uber 1 @ Epicfest"),
        (2, "Future Uber 2 @ Epicfest"),
    ]
    # No padding -> no chips.
    assert build_tracks(banner_pulls, {}, {}, future={})["legend"][0]["future_chips"] == []


def test_plan_highlight_keys_indices_by_representative_banner():
    option = SubsetPlan(frozenset({"Bahamut"}), Path((Pull(0, "Y", "Bahamut", U),), 1, 0))
    marks = plan_highlight(option, {"X": ["X", "Y"], "Y": ["X", "Y"]})
    assert (marks.path, marks.targets) == ({"X": {0}}, {"X": {0: "Bahamut"}})
    assert (marks.gpath, marks.gtargets) == ({}, {})


def test_plan_highlight_routes_guaranteed_pulls_to_the_guaranteed_column():
    pulls = (Pull(0, "X", "Cat", R), Pull(0, "X", "Mecha", U, guaranteed=True))
    option = SubsetPlan(frozenset({"Mecha"}), Path(pulls, 0, 3))
    marks = plan_highlight(option, {})
    assert (marks.path, marks.targets) == ({"X": {0}}, {})
    assert (marks.gpath, marks.gtargets) == ({"X": {0}}, {"X": {0: "Mecha"}})


def test_build_tracks_flags_unowned_uber_as_new():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    entry = build_tracks(banner_pulls, {}, {}, owned=set())["rows"][0]["a"][0]
    assert entry["new"] is True


def test_build_tracks_owned_uber_is_not_new():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    entry = build_tracks(banner_pulls, {}, {}, owned={"Bahamut"})["rows"][0]["a"][0]
    assert entry["new"] is False


def test_build_tracks_rare_cat_is_never_new():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    entry = build_tracks(banner_pulls, {}, {}, owned=set())["rows"][0]["a"][0]
    assert entry["new"] is False


def test_build_tracks_marks_a_future_uber_placeholder_green_and_new():
    banner_pulls = {"X": [TrackPull(1, "A", "Future Uber 1", U)]}
    entry = build_tracks(banner_pulls, {}, {}, owned=set())["rows"][0]["a"][0]
    # A placeholder is by definition uncollected (green name) and new to the banner
    # (the "new" pill); ``future`` renders it as plain text instead of a popup link.
    assert entry["future"] is True
    assert entry["new"] is True and entry["debut"] is True
    assert entry["owned"] is False and entry["wanted"] is False


def test_build_tracks_real_cats_are_not_future():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    entry = build_tracks(banner_pulls, {}, {}, owned=set())["rows"][0]["a"][0]
    assert entry["future"] is False


def test_build_tracks_future_map_fills_the_legend_steppers():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    track = build_tracks(banner_pulls, {}, {}, future={"X": 2})
    assert track["show_future"] is True and track["padded"] is True
    assert track["legend"][0]["future"] == 2
    assert json.loads(track["legend"][0]["keys"]) == ["X"]


def test_build_tracks_without_a_future_map_renders_no_steppers():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    track = build_tracks(banner_pulls, {}, {})
    assert track["show_future"] is False and track["padded"] is False
    assert "keys" not in track["legend"][0]


def test_trace_marks_light_the_walk_up_to_the_clicked_cell():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Kasa Jizo", U),
            TrackPull(3, "A", "Bahamut", U),
        ]
    }
    marks = trace_marks(banner_pulls, {}, {}, "1", 4)
    assert marks.path == {"X": {0, 2, 4}}
    assert marks.targets == {"X": {4: "Bahamut"}}
    assert marks.nexts == {"X": {6}}  # the striped "you land here next" cell


def test_trace_marks_follow_a_dupe_hop():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Pogo", R),
            TrackPull(3, "B", "Kasa Jizo", U),
        ]
    }
    rerolls = {"X": [TrackPull(2, "A", "Sniper Cat", R, steps=1, realized=True)]}
    marks = trace_marks(banner_pulls, rerolls, {}, "1", 5)
    assert marks.path == {"X": {0, 2, 5}}
    assert marks.targets == {"X": {5: "Kasa Jizo"}}
    assert marks.nexts == {"X": {7}}


def test_trace_marks_stop_when_a_hop_jumps_past_the_cell():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Pogo", R),
            TrackPull(3, "A", "Bahamut", U),
        ]
    }
    rerolls = {"X": [TrackPull(2, "A", "Sniper Cat", R, steps=1, realized=True)]}
    marks = trace_marks(banner_pulls, rerolls, {}, "1", 4)
    # The reroll at 2A hops to 3B, so 3A is unreachable by straight singles on this seed:
    # nothing before it lights up - just the clicked cat gets its pill (godfat's pick),
    # and the nominal continuation (+2) is striped: got this cat somehow, you land there.
    assert marks.path == {}
    assert marks.targets == {"X": {4: "Bahamut"}}
    assert marks.shared == {}
    assert marks.nexts == {"X": {6}}


def test_trace_marks_guaranteed_click_marks_the_column_uber():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Kasa Jizo", U)]}
    guaranteed = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Kasli", U)]}
    marks = trace_marks(banner_pulls, {}, {}, "1", 2, guaranteed_pulls=guaranteed, guaranteed=True)
    # The singles that reach 2A light, and the guaranteed column's uber there is the pill.
    assert marks.path == {"X": {0, 2}}
    assert marks.gpath == {"X": {2}}
    assert marks.gtargets == {"X": {2: "Kasli"}}
    assert marks.targets == {}


def test_trace_marks_guaranteed_click_lights_the_multis_own_draws():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Kasa Jizo", U),
            TrackPull(3, "A", "Bath Cat", R),
            TrackPull(4, "A", "Bahamut", U),
        ]
    }
    guaranteed = {"X": [TrackPull(2, "A", "G2", U)]}
    marks = trace_marks(
        banner_pulls,
        {},
        {},
        "1",
        2,
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_sizes={"X": 3},
    )
    # A 3-roll guaranteed started on 2A draws 2A and 3A; its last roll (4A) is swapped
    # for the uber, so that cell stays unlit while the walk there (1A) lights as before,
    # and the landing - one half-step past the swap, track flipped (4B) - is striped.
    assert marks.path == {"X": {0, 2, 4}}
    assert marks.gpath == {"X": {2}}
    assert marks.gtargets == {"X": {2: "G2"}}
    assert marks.nexts == {"X": {7}}


def test_trace_marks_guaranteed_draws_stop_at_the_rolled_window():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Kasa Jizo", U)]}
    guaranteed = {"X": [TrackPull(2, "A", "G2", U)]}
    marks = trace_marks(
        banner_pulls,
        {},
        {},
        "1",
        2,
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_sizes={"X": 11},
    )
    # The 11-roll's later draws fall past the rolled cells: light what the window shows,
    # and skip the striped landing (it can't be placed without walking the whole chain).
    assert marks.path == {"X": {0, 2}}
    assert marks.gtargets == {"X": {2: "G2"}}
    assert marks.nexts == {}


def test_trace_marks_guaranteed_click_on_unreachable_cell_marks_only_the_uber():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R), TrackPull(3, "A", "X", U)]
    }
    guaranteed = {
        "X": [
            TrackPull(1, "A", "G1", U),
            TrackPull(2, "A", "G2", U),
            TrackPull(3, "A", "G3", U),
        ]
    }
    rerolls = {"X": [TrackPull(2, "A", "Sniper Cat", R, steps=1, realized=True)]}
    marks = trace_marks(
        banner_pulls, rerolls, {}, "1", 4, guaranteed_pulls=guaranteed, guaranteed=True
    )
    # 3A's start is unreachable, so the guaranteed uber stands alone - no lit path.
    assert marks.path == {}
    assert marks.gpath == {}
    assert marks.gtargets == {"X": {4: "G3"}}


def test_trace_marks_unreachable_guaranteed_still_stripes_the_landing():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Pogo", R),
            TrackPull(3, "A", "X", U),
            TrackPull(4, "A", "Bath Cat", R),
        ]
    }
    guaranteed = {"X": [TrackPull(3, "A", "G3", U)]}
    rerolls = {"X": [TrackPull(2, "A", "Sniper Cat", R, steps=1, realized=True)]}
    marks = trace_marks(
        banner_pulls,
        rerolls,
        {},
        "1",
        4,
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_sizes={"X": 2},
    )
    # No clean route to 3A, but the multi started there still plays: its first draw is 3A
    # itself (lit), its second is swapped for G3, and the seed lands one half-step past the
    # swapped 4A - stripe 4B. The walk in stays dark (no faked path to an unreachable cell).
    assert marks.path == {"X": {4}}
    assert marks.gpath == {"X": {4}}
    assert marks.gtargets == {"X": {4: "G3"}}
    assert marks.nexts == {"X": {7}}


def test_trace_marks_unreachable_guaranteed_lights_the_multis_own_draws():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Pogo", R),
            TrackPull(3, "A", "X", U),
            TrackPull(4, "A", "Bath Cat", R),
            TrackPull(5, "A", "Sniper Cat", R),
        ]
    }
    guaranteed = {"X": [TrackPull(3, "A", "G3", U)]}
    rerolls = {"X": [TrackPull(2, "A", "Sniper Cat", R, steps=1, realized=True)]}
    marks = trace_marks(
        banner_pulls,
        rerolls,
        {},
        "1",
        4,
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_sizes={"X": 3},
    )
    # 3A is unreachable by clean singles, but a 3-roll guaranteed started there draws 3A
    # then 4A (its in-between cell), swaps its last roll for G3, and lands past 5A: the
    # cells the multi visits light even without a lit route in.
    assert marks.path == {"X": {4, 6}}
    assert marks.gpath == {"X": {4}}
    assert marks.gtargets == {"X": {4: "G3"}}


def test_trace_marks_guaranteed_click_without_a_guarantee_marks_nothing():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Kasa Jizo", U)]}
    marks = trace_marks(banner_pulls, {}, {}, "1", 2, guaranteed_pulls={}, guaranteed=True)
    assert marks == TrackMarks()


def test_trace_marks_share_steps_with_walk_alike_banners():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Kasa Jizo", U)],
        "Y": [TrackPull(1, "A", "Bath Cat", R), TrackPull(2, "A", "Kasa Jizo", U)],
    }
    marks = trace_marks(banner_pulls, {}, {}, "1", 2)
    # Y walks the same path (a filler rare may differ) and gives the same target cat.
    assert marks.shared == {"Y": {0, 2}}


def test_trace_marks_ignore_a_stale_click():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    assert trace_marks(banner_pulls, {}, {}, "9", 0).path == {}
    assert trace_marks(banner_pulls, {}, {}, "1", 400).path == {}


def test_trace_marks_reroll_click_targets_the_dupe_branch_not_the_clean_roll():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Kasa Jizo", U),
            TrackPull(3, "A", "Onmyoji", R),
        ]
    }
    rerolls = {"X": [TrackPull(3, "A", "Sniper Cat", R, steps=1)]}
    clean = trace_marks(banner_pulls, rerolls, {}, "1", 4)
    dupe = trace_marks(banner_pulls, rerolls, {}, "1", 4, reroll=True)
    # The clean click keeps the same track (+2 next); the dupe pick pills the reroll and
    # stripes past its extra hop (4 + 2 + 1 step = 7, flipping the track). The straight
    # chain arrives clean here, so only the clean pick lights the walk in.
    assert clean.targets == {"X": {4: "Onmyoji"}}
    assert (clean.path, clean.nexts) == ({"X": {0, 2, 4}}, {"X": {6}})
    assert dupe.targets == {"X": {4: "Sniper Cat"}}
    assert (dupe.path, dupe.nexts) == ({}, {"X": {7}})


def test_trace_marks_on_a_switched_cell_pick_the_two_branches_separately():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R, steps=1, realized=True)]}
    clean = trace_marks(banner_pulls, rerolls, {}, "1", 2)
    dupe = trace_marks(banner_pulls, rerolls, {}, "1", 2, reroll=True)
    # The straight chain dupes on arrival, so it's the DUPE pick that lights the walk and
    # follows the track switch; the clean roll is a "had you arrived otherwise" pill that
    # keeps the same track (+2).
    assert clean.targets == {"X": {2: "Pogo"}}
    assert (clean.path, clean.nexts) == ({}, {"X": {4}})
    assert dupe.targets == {"X": {2: "Jurassic Cat"}}
    assert (dupe.path, dupe.nexts) == ({"X": {0, 2}}, {"X": {5}})


def test_trace_marks_reroll_click_marks_nothing_without_a_dupe_branch():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Kasa Jizo", U)]}
    assert trace_marks(banner_pulls, {}, {}, "1", 2, reroll=True) == TrackMarks()


def test_trace_marks_guaranteed_reroll_click_marks_the_reroll_column_uber():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    guaranteed = {"X": [TrackPull(2, "A", "Bahamut", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Kasli", U)]}
    clean = trace_marks(
        banner_pulls, rerolls, {}, "1", 2, guaranteed_pulls=guaranteed, guaranteed=True
    )
    dupe = trace_marks(
        banner_pulls,
        rerolls,
        {},
        "1",
        2,
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_rerolls=guaranteed_rerolls,
        reroll=True,
    )
    assert clean.gtargets == {"X": {2: "Bahamut"}}
    assert dupe.gtargets == {"X": {2: "Kasli"}}


def test_trace_marks_guaranteed_branch_picks_follow_their_own_chains():
    # 2A dupes 1A: the clean guaranteed pick plays the multi from the clean roll (3A next),
    # the dupe pick from the reroll's hop (steps=1 -> 3B next), so their draws differ.
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Pogo", R),
            TrackPull(3, "A", "Bath Cat", R),
            TrackPull(3, "B", "Tin Cat", R),
        ]
    }
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R, steps=1, realized=True)]}
    guaranteed = {"X": [TrackPull(2, "A", "Kasli", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Kasli", U)]}
    common = dict(
        guaranteed_pulls=guaranteed,
        guaranteed=True,
        guaranteed_sizes={"X": 3},
        guaranteed_rerolls=guaranteed_rerolls,
    )
    clean = trace_marks(banner_pulls, rerolls, {}, "1", 2, **common)
    dupe = trace_marks(banner_pulls, rerolls, {}, "1", 2, reroll=True, **common)
    # Clean: multi draws 2A + 3A (clean chain), landing striped past the swap; no walk in
    # (the straight chain dupes on arrival, disagreeing with the clean pick).
    assert clean.path == {"X": {2, 4}}
    assert clean.galt_targets == {}
    # Dupe: the walk in lights (the chain does dupe), and the multi hops to 3B instead.
    assert dupe.path == {"X": {0, 2, 5}}
    assert dupe.galt_targets == {"X": {2}}
    assert clean.gtargets == dupe.gtargets == {"X": {2: "Kasli"}}


def test_build_tracks_guaranteed_pill_lands_on_the_picked_branch_only():
    # Clean and dupe guaranteed columns award the SAME uber: only galt_targets can say
    # which line the pill sits on.
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    guaranteed = {"X": [TrackPull(2, "A", "Kasli", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Kasli", U)]}
    clean_marks = TrackMarks(gtargets={"X": {2: "Kasli"}})
    dupe_marks = TrackMarks(gtargets={"X": {2: "Kasli"}}, galt_targets={"X": {2}})
    kwargs = dict(guaranteed=guaranteed, guaranteed_rerolls=guaranteed_rerolls)
    clean = build_tracks(banner_pulls, rerolls, {}, marks=clean_marks, **kwargs)
    dupe = build_tracks(banner_pulls, rerolls, {}, marks=dupe_marks, **kwargs)
    clean_cell, dupe_cell = clean["rows"][1]["ga"][0], dupe["rows"][1]["ga"][0]
    assert (clean_cell["target"], clean_cell["alt"]["target"]) == (True, False)
    assert (dupe_cell["target"], dupe_cell["alt"]["target"]) == (False, True)


def test_trace_marks_guaranteed_reroll_click_without_a_reroll_column_marks_nothing():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    guaranteed = {"X": [TrackPull(2, "A", "Bahamut", U)]}
    marks = trace_marks(
        banner_pulls, {}, {}, "1", 2, guaranteed_pulls=guaranteed, guaranteed=True, reroll=True
    )
    assert marks == TrackMarks()


def test_build_tracks_stripes_the_next_cell_and_extends_to_show_it():
    banner_pulls = {
        "X": [
            TrackPull(1, "A", "Pogo", R),
            TrackPull(2, "A", "Kasa Jizo", U),
            TrackPull(3, "A", "Bahamut", U),
        ]
    }
    marks = TrackMarks(nexts={"X": {4}})
    track = build_tracks(banner_pulls, {}, {}, marks=marks, rows=1)
    # The landing mark pulls the table out to its row, like path marks do.
    assert len(track["rows"]) == 3
    assert track["rows"][2]["a"][0]["next"] is True
    assert track["rows"][0]["a"][0]["next"] is False


def test_build_tracks_marks_an_owned_cat():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    entry = build_tracks(banner_pulls, {}, {}, owned={"Pogo"})["rows"][0]["a"][0]
    assert entry["owned"] is True


def test_build_tracks_stars_a_wishlisted_cat():
    banner_pulls = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    entry = build_tracks(banner_pulls, {}, {}, wanted={"Bahamut"})["rows"][0]["a"][0]
    assert entry["wanted"] is True


def test_build_tracks_guaranteed_uber_can_be_wishlisted():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U)]}
    row = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed, wanted={"Trixi the Merc"})[
        "rows"
    ][0]
    assert row["ga"][0]["wanted"] is True


def test_build_tracks_highlights_the_guaranteed_column_cell():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U)]}
    marks = TrackMarks(path={"X": {0}}, gpath={"X": {0}}, gtargets={"X": {0: "Trixi the Merc"}})
    track = build_tracks(banner_pulls, {}, {}, marks=marks, guaranteed=guaranteed)
    entry = track["rows"][0]["ga"][0]
    assert (entry["on_path"], entry["target"]) == (True, True)
    assert track["rows"][0]["a"][0]["cat"] == "Shaman Cat"


def test_build_tracks_guaranteed_cell_off_path_is_not_highlighted():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U)]}
    entry = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed)["rows"][0]["ga"][0]
    assert (entry["on_path"], entry["target"]) == (False, False)


def test_build_tracks_renders_the_guaranteed_columns():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R), TrackPull(1, "B", "Pogo", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U), TrackPull(1, "B", "Kasli", U)]}
    track = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed)
    assert track["has_guaranteed"] is True
    row = track["rows"][0]
    assert [e["cat"] for e in row["ga"]] == ["Trixi the Merc"]
    assert [e["cat"] for e in row["gb"]] == ["Kasli"]
    assert row["ga"][0]["rarity"] == "Uber Super Rare"


def test_build_tracks_without_a_guarantee_omits_the_columns():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    track = build_tracks(banner_pulls, {}, {}, guaranteed={"X": []})
    assert track["has_guaranteed"] is False
    assert track["rows"][0]["ga"] == []


def test_build_tracks_guaranteed_cell_stacks_only_guaranteed_banners():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Shaman Cat", R)],
        "Y": [TrackPull(1, "A", "Pogo", R)],
    }
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U)], "Y": []}
    row = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed)["rows"][0]
    assert [(e["tag"], e["cat"]) for e in row["ga"]] == [("1", "Trixi the Merc")]


def test_build_tracks_guaranteed_uber_can_be_new():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Trixi the Merc", U)]}
    row = build_tracks(banner_pulls, {}, {}, owned=set(), guaranteed=guaranteed)["rows"][0]
    assert row["ga"][0]["new"] is True


def test_build_tracks_skips_an_empty_guaranteed_cell():
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "", U)]}
    track = build_tracks(banner_pulls, {}, {}, guaranteed=guaranteed)
    assert track["rows"][0]["ga"] == []


def test_build_tracks_guaranteed_cell_shows_the_dupe_reroll():
    # 2A repeats 1A, so it dupes: the guaranteed multi started there rerolls its first
    # roll and ends on a different uber - godfat's guaranteed R cell.
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    guaranteed = {"X": [TrackPull(2, "A", "Bahamut", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Kasli", U, seed=77)]}
    cell = build_tracks(
        banner_pulls, rerolls, {}, guaranteed=guaranteed, guaranteed_rerolls=guaranteed_rerolls
    )["rows"][1]["ga"][0]
    assert cell["cat"] == "Bahamut"
    assert cell["alt"] == {
        "cat": "Kasli",
        "seed": 77,
        "guaranteed": True,
        "future": False,
        "target": False,
    }


def test_build_tracks_guaranteed_dupe_line_rides_a_realized_bounce():
    banner_pulls = {"X": [TrackPull(1, "A", "Aset", U), TrackPull(2, "A", "Onmyoji", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Pirate", R, steps=1, realized=True)]}
    guaranteed = {"X": [TrackPull(2, "A", "Bahamut", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Kasli", U, seed=9)]}
    cell = build_tracks(
        banner_pulls, rerolls, {}, guaranteed=guaranteed, guaranteed_rerolls=guaranteed_rerolls
    )["rows"][1]["ga"][0]
    assert cell["alt"]["cat"] == "Kasli"


def test_build_tracks_guaranteed_dupe_line_quiet_when_the_cell_cannot_dupe():
    # No reroll on the normal cell -> no "if dupe" line in its guaranteed column either.
    banner_pulls = {"X": [TrackPull(1, "A", "Shaman Cat", R)]}
    guaranteed = {"X": [TrackPull(1, "A", "Bahamut", U)]}
    guaranteed_rerolls = {"X": [TrackPull(1, "A", "Kasli", U, seed=9)]}
    cell = build_tracks(
        banner_pulls, {}, {}, guaranteed=guaranteed, guaranteed_rerolls=guaranteed_rerolls
    )["rows"][0]["ga"][0]
    assert cell.get("alt") is None


def test_build_tracks_guaranteed_dupe_line_can_be_a_future_uber():
    banner_pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(2, "A", "Jurassic Cat", R)]}
    guaranteed = {"X": [TrackPull(2, "A", "Bahamut", U)]}
    guaranteed_rerolls = {"X": [TrackPull(2, "A", "Future Uber 1 @ X", U, seed=9)]}
    cell = build_tracks(
        banner_pulls, rerolls, {}, guaranteed=guaranteed, guaranteed_rerolls=guaranteed_rerolls
    )["rows"][1]["ga"][0]
    assert (cell["alt"]["future"], cell["alt"]["future_n"]) == (True, "1")


def test_build_tracks_every_entry_carries_its_own_dice_seed():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Pogo", R, seed=5)],
        "Y": [
            TrackPull(1, "A", "Kasli", U, seed=5),
            TrackPull(2, "A", "Pogo", R, seed=7),
        ],
    }
    track = build_tracks(banner_pulls, {}, {})
    assert [e["seed"] for e in track["rows"][0]["a"]] == [5, 5]
    assert [e["seed"] for e in track["rows"][1]["a"]] == [7]


def test_plan_seed_is_the_state_after_the_last_pull():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7), TrackPull(2, "A", "Dog", R, seed=8)]}
    )
    plan = Path((Pull(0, "X", "Cat", R), Pull(2, "X", "Dog", R)), 2, 0)
    assert plan_seed(plan, graphs) == 8


def test_plan_seed_on_a_dupe_is_the_reroll_seed():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7), TrackPull(2, "A", "Cat", R, seed=8)]},
        rerolls={"X": [TrackPull(2, "A", "Dog", R, seed=9)]},
    )
    plan = Path((Pull(2, "X", "Dog", R),), 1, 0)
    assert plan_seed(plan, graphs) == 9


def test_plan_seed_guaranteed_pull_reads_the_guaranteed_column():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7)]},
        {"X": [TrackPull(1, "A", "Mecha", U, seed=10)]},
    )
    plan = Path((Pull(0, "X", "Mecha", U, guaranteed=True),), 0, 3)
    assert plan_seed(plan, graphs) == 10


def test_plan_seed_empty_plan_is_none():
    assert plan_seed(Path((), 0, 0), []) is None


def test_plan_landing_is_the_cell_after_the_last_pull():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7), TrackPull(2, "A", "Dog", R, seed=8)]}
    )
    plan = Path((Pull(0, "X", "Cat", R), Pull(2, "X", "Dog", R)), 2, 0)
    assert plan_landing(plan, graphs) == 4


def test_plan_landing_on_a_dupe_follows_the_hop():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7), TrackPull(2, "A", "Cat", R, seed=8)]},
        rerolls={"X": [TrackPull(2, "A", "Dog", R, seed=9, steps=1)]},
    )
    plan = Path((Pull(0, "X", "Cat", R), Pull(2, "X", "Dog", R)), 2, 0)
    # The second pull dupes and rerolls: it continues 2 + steps on, flipping the track.
    assert plan_landing(plan, graphs) == 5


def test_plan_landing_guaranteed_multi_lands_past_the_swapped_roll():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Cat", R, seed=7), TrackPull(2, "A", "Dog", R, seed=8)]},
        {"X": [TrackPull(1, "A", "Mecha", U, seed=10)]},
    )
    # A 2-roll guaranteed from 1A: draw 1A, swap 2A for the uber, land on 2B.
    plan = Path(
        (Pull(0, "X", "Cat", R), Pull(0, "X", "Mecha", U, guaranteed=True)),
        0,
        3,
    )
    assert plan_landing(plan, graphs) == 3


def test_plan_landing_empty_plan_is_none():
    assert plan_landing(Path((), 0, 0), []) is None


def test_plan_seed_resolves_a_conditional_dupe_by_the_walk():
    graphs = build_graphs(
        {
            "X": [
                TrackPull(1, "A", "Dog", R, seed=1),
                TrackPull(2, "A", "Cat", R, seed=2),
                TrackPull(3, "A", "Cat", R, seed=3),
                TrackPull(4, "B", "Bird", R, seed=4),
            ]
        },
        rerolls={
            "X": [
                TrackPull(3, "A", "Bird", R, seed=5, steps=1),
                TrackPull(4, "B", "Fish", R, seed=6, steps=1),
            ]
        },
    )
    pulls = (
        Pull(0, "X", "Dog", R),
        Pull(2, "X", "Cat", R),
        Pull(4, "X", "Bird", R),
        Pull(7, "X", "Fish", R),
    )
    assert plan_seed(Path(pulls, 4, 0), graphs) == 6


def test_plan_summary_reports_cost_label_for_a_ticket_plan():
    leg = Leg("X", "Single pull", 0, (Pull(0, "X", "Bahamut", U),))
    option = SubsetPlan(frozenset({"Bahamut"}), Path(leg.pulls, 1, 0, (leg,)))
    assert plan_summary([option], {"X": ["X"]})[0]["cost_label"] == "1 ticket"


def test_plan_summary_lists_the_pulled_cats_per_leg():
    leg = Leg("X", "Single pull", 0, (Pull(0, "X", "Bahamut", U),))
    option = SubsetPlan(frozenset({"Bahamut"}), Path(leg.pulls, 1, 0, (leg,)))
    cats = plan_summary([option], {"X": ["X"]})[0]["legs"][0]["cats"]
    assert [c["name"] for c in cats] == ["Bahamut"]


def test_plan_summary_marks_the_targets_in_a_leg():
    leg = Leg("X", "Single pull", 0, (Pull(0, "X", "Bahamut", U), Pull(1, "X", "Pogo", R)))
    option = SubsetPlan(frozenset({"Bahamut"}), Path(leg.pulls, 2, 0, (leg,)))
    cats = plan_summary([option], {"X": ["X"]})[0]["legs"][0]["cats"]
    assert [c["target"] for c in cats] == [True, False]


def test_plan_summary_marks_owned_and_wishlisted_cats():
    leg = Leg("X", "Single pull", 0, (Pull(0, "X", "Pogo", R), Pull(1, "X", "Kasli", U)))
    option = SubsetPlan(frozenset({"Kasli"}), Path(leg.pulls, 2, 0, (leg,)))
    summary = plan_summary([option], {"X": ["X"]}, owned={"Pogo"}, wanted={"Kasli"})
    cats = summary[0]["legs"][0]["cats"]
    assert [(c["owned"], c["wanted"]) for c in cats] == [(True, False), (False, True)]


def test_plan_summary_flags_an_unowned_uber_as_new():
    leg = Leg("X", "Single pull", 0, (Pull(0, "X", "Kasli", U),))
    option = SubsetPlan(frozenset({"Kasli"}), Path(leg.pulls, 1, 0, (leg,)))
    assert plan_summary([option], {"X": ["X"]})[0]["legs"][0]["cats"][0]["new"] is True


def test_plan_summary_counts_ticket_funded_single_pulls():
    pulls = tuple(Pull(i, "X", "Bahamut", U) for i in range(3))
    leg = Leg("X", "Single pull", 0, pulls)
    option = SubsetPlan(frozenset({"Bahamut"}), Path(pulls, 3, 0, (leg,)))
    assert plan_summary([option], {"X": ["X"]})[0]["legs"][0]["tickets"] == 3


def test_plan_summary_splits_a_mixed_single_pull_leg_into_tickets_and_catfood():
    pulls = tuple(Pull(i, "X", "Bahamut", U) for i in range(3))
    leg = Leg("X", "Single pull", 150, pulls)
    option = SubsetPlan(frozenset({"Bahamut"}), Path(pulls, 2, 1, (leg,)))
    assert plan_summary([option], {"X": ["X"]})[0]["legs"][0]["tickets"] == 2


def test_plan_summary_never_reads_a_catfood_multi_roll_as_tickets():
    pulls = tuple(Pull(i, "X", "Bahamut", U) for i in range(11))
    leg = Leg("X", "11-roll (guaranteed)", 1500, pulls)
    option = SubsetPlan(frozenset({"Bahamut"}), Path(pulls, 0, 10, (leg,)))
    assert plan_summary([option], {"X": ["X"]})[0]["legs"][0]["tickets"] == 0


def test_plan_summary_counts_capsule_pulls_as_their_own_currency():
    pulls = tuple(Pull(i, "Platinum Capsules", "Bahamut", U) for i in range(2))
    leg = Leg("Platinum Capsules", "Single pull", 0, pulls, currency="platinum")
    option = SubsetPlan(frozenset({"Bahamut"}), Path(pulls, 0, 0, (leg,), platinum_used=2))
    summary = plan_summary([option], {"Platinum Capsules": ["Platinum Capsules"]})[0]
    leg_summary = summary["legs"][0]
    # A platinum leg spends platinum tickets, never rare ones, and the label reads apart.
    assert (leg_summary["tickets"], leg_summary["platinum"], leg_summary["legend"]) == (0, 2, 0)
    assert summary["cost_label"] == "2 platinum tickets"


def _single(index, banner, cat, rarity, cost=0):
    return Leg(banner, "Single pull", cost, (Pull(index, banner, cat, rarity),))


def _plan(targets, moves, tickets=0, catfood=0):
    pulls = tuple(pull for leg in moves for pull in leg.pulls)
    return SubsetPlan(frozenset(targets), Path(pulls, tickets, catfood, tuple(moves)))


def test_plan_shared_marks_a_filler_pull_even_when_the_cat_differs():
    graphs = build_graphs(
        {
            "X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Bahamut", U)],
            "Y": [TrackPull(1, "A", "Rover Cat", R), TrackPull(2, "A", "Kasli", U)],
        }
    )
    option = _plan({"Bahamut"}, (_single(0, "X", "Pogo", R), _single(2, "X", "Bahamut", U)), 2)
    shared, gshared = plan_shared(option, graphs, {})
    assert shared == {"Y": {0}}
    assert gshared == {}


def test_plan_shared_marks_a_target_pull_where_the_same_cat_drops():
    graphs = build_graphs(
        {"X": [TrackPull(1, "A", "Bahamut", U)], "Y": [TrackPull(1, "A", "Bahamut", U)]}
    )
    option = _plan({"Bahamut"}, (_single(0, "X", "Bahamut", U),), 1)
    shared, _gshared = plan_shared(option, graphs, {})
    assert shared == {"Y": {0}}


def test_plan_shared_rejects_a_pull_whose_walk_diverges():
    graphs = build_graphs(
        {
            "X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Jurassic Cat", R)],
            "Y": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Pogo", R)],
        },
        rerolls={"Y": [TrackPull(2, "A", "Jurassic Cat", R)]},
    )
    option = _plan({"Jurassic Cat"}, (_single(2, "X", "Jurassic Cat", R),), 1)
    shared, _gshared = plan_shared(option, graphs, {})
    assert shared == {}


def test_plan_shared_rejects_a_filler_swap_that_would_dupe_the_next_pull():
    graphs = build_graphs(
        {
            "X": [TrackPull(1, "A", "Ape", R), TrackPull(2, "A", "Bee", R)],
            "Y": [TrackPull(1, "A", "Bee", R)],
            "Z": [TrackPull(1, "A", "Cow", R)],
        },
        rerolls={"X": [TrackPull(2, "A", "Rat", R, steps=1)]},
    )
    option = _plan({"Bee"}, (_single(0, "X", "Ape", R), _single(2, "X", "Bee", R)), 2)
    shared, _gshared = plan_shared(option, graphs, {})
    assert shared == {"Z": {0}}


def _guaranteed_multi_fixture(y_uber="Mecha"):
    graphs = build_graphs(
        {
            "X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Rover Cat", R)],
            "Y": [TrackPull(1, "A", "Nymph Cat", R), TrackPull(2, "A", "Delinquent Cat", R)],
        },
        {"X": [TrackPull(1, "A", "Mecha", U)], "Y": [TrackPull(1, "A", y_uber, U)]},
    )
    move = Leg(
        "X",
        "3-roll (guaranteed)",
        450,
        (
            Pull(0, "X", "Pogo", R),
            Pull(2, "X", "Rover Cat", R),
            Pull(0, "X", "Mecha", U, guaranteed=True),
        ),
    )
    return graphs, _plan({"Mecha"}, (move,), catfood=3)


def test_plan_shared_multi_needs_only_the_walk_and_the_targeted_uber():
    graphs, option = _guaranteed_multi_fixture()
    multis = {"X": [Multi(3, 450)], "Y": [Multi(3, 450)]}
    shared, gshared = plan_shared(option, graphs, {}, multis)
    assert shared == {"Y": {0, 2}}
    assert gshared == {"Y": {0}}


def test_plan_shared_multi_not_on_offer_elsewhere_is_not_interchangeable():
    graphs, option = _guaranteed_multi_fixture()
    assert plan_shared(option, graphs, {}, {"X": [Multi(3, 450)]}) == ({}, {})


def test_plan_shared_multi_missing_the_targeted_uber_is_not_interchangeable():
    graphs, option = _guaranteed_multi_fixture(y_uber="Kasli")
    multis = {"X": [Multi(3, 450)], "Y": [Multi(3, 450)]}
    assert plan_shared(option, graphs, {}, multis) == ({}, {})


def test_plan_shared_never_offers_a_capped_ticket_gacha_as_an_alternative():
    pulls = [TrackPull(1, "A", "Pogo", R)]
    graphs = build_graphs({"X": list(pulls), "Platinum Capsules": list(pulls)})
    option = _plan({"Pogo"}, (_single(0, "X", "Pogo", R),), 1)
    shared, _gshared = plan_shared(option, graphs, {}, exclude={"Platinum Capsules"})
    assert shared == {}


def test_plan_shared_keys_marks_by_the_representative_banner():
    pulls = [TrackPull(1, "A", "Pogo", R)]
    graphs = build_graphs({"X": list(pulls), "Y": list(pulls), "Z": list(pulls)})
    equivalents = {"Y": ["Y", "Z"], "Z": ["Y", "Z"]}
    option = _plan({"Pogo"}, (_single(0, "X", "Pogo", R),), 1)
    shared, _gshared = plan_shared(option, graphs, equivalents)
    assert shared == {"Y": {0}}


def test_plan_summary_shortens_leg_names_to_display_titles():
    leg = _single(0, "New unit Bahamut added!", "Bahamut", U)
    option = _plan({"Bahamut"}, (leg,), 1)
    summary = plan_summary([option], {}, titles={"New unit Bahamut added!": "The Dynamites"})
    assert summary[0]["legs"][0]["names"] == ["The Dynamites"]


def test_build_tracks_marks_an_interchangeable_entry():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Pogo", R)],
        "Y": [TrackPull(1, "A", "Pogo", R)],
    }
    marks = TrackMarks(path={"X": {0}}, shared={"Y": {0}})
    track = build_tracks(banner_pulls, {}, {}, marks=marks)
    cell = track["rows"][0]["a"]
    assert [(e["on_path"], e["shared"]) for e in cell] == [(True, False), (False, True)]
    assert track["has_shared"] is True


def test_build_tracks_guaranteed_entry_can_be_shared():
    banner_pulls = {
        "X": [TrackPull(1, "A", "Shaman Cat", R)],
        "Y": [TrackPull(1, "A", "Shaman Cat", R)],
    }
    guaranteed = {"X": [TrackPull(1, "A", "Mecha", U)], "Y": [TrackPull(1, "A", "Mecha", U)]}
    marks = TrackMarks(gpath={"X": {0}}, gshared={"Y": {0}})
    track = build_tracks(banner_pulls, {}, {}, marks=marks, guaranteed=guaranteed)
    cell = track["rows"][0]["ga"]
    assert [(e["on_path"], e["shared"]) for e in cell] == [(True, False), (False, True)]


def test_build_tracks_without_marks_has_no_shared():
    track = build_tracks({"X": [TrackPull(1, "A", "Pogo", R)]}, {}, {})
    assert track["has_shared"] is False
    assert track["rows"][0]["a"][0]["shared"] is False


def test_build_tracks_legend_uses_display_titles():
    banner_pulls = {"New unit Bahamut added!": [TrackPull(1, "A", "Bahamut", U)]}
    track = build_tracks(banner_pulls, {}, {}, titles={"New unit Bahamut added!": "The Dynamites"})
    assert track["legend"][0]["names"] == ["The Dynamites"]


def test_subset_solutions_marks_interchangeable_steps_on_the_track():
    pulls = {
        "X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Bahamut", U)],
        "Y": [TrackPull(1, "A", "Rover Cat", R), TrackPull(2, "A", "Kasli", U)],
    }
    (solution,) = subset_solutions(pulls, {}, {}, {"Bahamut"}, tickets=2, catfood=0)
    cells = solution["track"]["rows"][0]["a"] + solution["track"]["rows"][1]["a"]
    assert [(e["cat"], e["shared"]) for e in cells] == [
        ("Pogo", False),
        ("Rover Cat", True),
        ("Bahamut", False),
        ("Kasli", False),
    ]


def test_subset_solutions_remembers_the_plans_final_pull():
    pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Bahamut", U, seed=8)]}
    (solution,) = subset_solutions(pulls, {}, {}, {"Bahamut"}, tickets=2, catfood=0)
    assert (solution["seed_after"], solution["last_cat"]) == (8, "Bahamut")


def test_subset_solutions_start_dupe_memory_reaches_the_search():
    pulls = {"X": [TrackPull(1, "A", "Pogo", R)]}
    rerolls = {"X": [TrackPull(1, "A", "Jurassic Cat", R, steps=1)]}
    (solution,) = subset_solutions(
        pulls, rerolls, {}, {"Jurassic Cat"}, tickets=1, catfood=0, last_cat="Pogo"
    )
    assert solution["found"] is True and solution["last_cat"] == "Jurassic Cat"


def test_subset_solutions_lists_unobtainable_picks_individually_not_as_combos():
    # Two picks that aren't on the banner: each shows as its own "Not found" row and never
    # multiplies into combos (with each other or the reachable pick) - the exponential flood
    # the small-target branch used to produce before filtering unobtainable up front.
    pulls = {"X": [TrackPull(1, "A", "Pogo", R), TrackPull(2, "A", "Bahamut", U)]}
    solutions = subset_solutions(
        pulls, {}, {}, {"Bahamut", "Ghost", "Phantom"}, tickets=2, catfood=0
    )
    found = [s["targets"] for s in solutions if s["found"]]
    not_found = sorted(s["targets"] for s in solutions if not s["found"])
    assert found == [["Bahamut"]]
    assert not_found == [["Ghost"], ["Phantom"]]


def test_subset_solutions_marks_every_row_exact_while_the_breakdown_is_exhaustive():
    pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Kasli", U)]}
    solutions = subset_solutions(pulls, {}, {}, {"Bahamut", "Kasli"}, tickets=2, catfood=0)
    assert all(s["exact"] for s in solutions)


def test_subset_solutions_detail_builds_a_track_only_for_the_rows_that_will_show_one():
    # 2^n rows each holding a 100-row table is hundreds of megabytes of HTML, so the rest
    # come back summary-only and subset_plan fills one in when its row is opened.
    pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Kasli", U)]}
    solutions = subset_solutions(
        pulls, {}, {}, {"Bahamut", "Kasli"}, tickets=2, catfood=0, detail=1
    )
    found = [s for s in solutions if s["found"]]
    assert len(found) == 3
    assert "track" in found[0]
    assert all("track" not in s for s in found[1:])
    # Summary-only still means priced and applicable - only the table is missing.
    assert all(s["cost_label"] and s["cats"] for s in found[1:])


def test_subset_plan_solves_one_named_subset_with_its_track():
    pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Kasli", U)]}
    row = subset_plan(pulls, {}, {}, {"Kasli"}, tickets=2, catfood=0)
    assert row["targets"] == ["Kasli"]
    assert row["track"]["rows"]


def test_subset_plan_is_none_when_the_budget_cannot_reach_those_cats():
    pulls = {"X": [TrackPull(1, "A", "Bahamut", U), TrackPull(2, "A", "Kasli", U)]}
    assert subset_plan(pulls, {}, {}, {"Kasli"}, tickets=0, catfood=0) is None


def test_a_wishlist_too_big_for_the_budget_still_gets_a_how_far_can_i_get_plan(monkeypatch):
    # The bounded branch used to answer "can\'t afford all of them" with nothing but one-cat
    # plans, which reads as the planner giving up. A budget short of the whole wishlist is
    # the normal case; the useful row is the biggest haul it does buy.
    monkeypatch.setattr("planner.services.SUBSET_TARGET_LIMIT", 2)
    pulls = {
        "X": [
            TrackPull(1, "A", "Bahamut", U),
            TrackPull(2, "A", "Kasli", U),
            TrackPull(3, "A", "Gao", U),
        ]
    }
    solutions = subset_solutions(pulls, {}, {}, {"Bahamut", "Kasli", "Gao"}, tickets=2, catfood=0)
    best = solutions[0]
    assert best["found"] and best["size"] == 2
    # Best-effort, so it says so rather than passing itself off as the cheapest plan.
    assert best["exact"] is False


def test_subset_solutions_flags_only_the_beams_whole_set_row_as_not_proven_cheapest(
    monkeypatch,
):
    # Past the limit the whole set comes from a bounded beam search while each single cat is
    # still solved exactly, so the UI can say which price is a floor and which is a best-so-far.
    monkeypatch.setattr("planner.services.SUBSET_TARGET_LIMIT", 2)
    pulls = {
        "X": [
            TrackPull(1, "A", "Bahamut", U),
            TrackPull(2, "A", "Kasli", U),
            TrackPull(3, "A", "Gao", U),
        ]
    }
    solutions = subset_solutions(pulls, {}, {}, {"Bahamut", "Kasli", "Gao"}, tickets=3, catfood=0)
    exact = {tuple(s["targets"]): s["exact"] for s in solutions if s["found"]}
    assert exact[("Bahamut", "Gao", "Kasli")] is False
    assert all(flag for key, flag in exact.items() if len(key) == 1)


@pytest.mark.parametrize(
    "rarity, title",
    [
        ("Normal", "Cat_(Normal_Cat)"),
        ("Special", "Cat_(Special_Cat)"),
        ("Rare", "Cat_(Rare_Cat)"),
        ("Super Rare", "Cat_(Super_Rare_Cat)"),
        ("Uber Super Rare", "Cat_(Uber_Rare_Cat)"),
        ("Legend Rare", "Cat_(Legend_Rare_Cat)"),
    ],
)
def test_wiki_url_titles_a_page_by_the_wikis_own_rarity_label(rarity, title):
    assert wiki_url("Cat", rarity) == WIKI_BASE + title


def test_wiki_url_underscores_the_spaces_in_a_multiword_name():
    assert wiki_url("Bahamut Cat", "Uber Super Rare") == WIKI_BASE + "Bahamut_Cat_(Uber_Rare_Cat)"


def test_wiki_url_keeps_an_apostrophe_literal():
    assert wiki_url("D'arktanyan", "Uber Super Rare") == WIKI_BASE + "D'arktanyan_(Uber_Rare_Cat)"


def test_wiki_url_keeps_an_ampersand_literal():
    # MediaWiki resolves '&' in the title path; percent-encoding it to %26 404s.
    assert wiki_url("Bunny & Canard", "Uber Super Rare") == (
        WIKI_BASE + "Bunny_&_Canard_(Uber_Rare_Cat)"
    )


def test_wiki_url_falls_back_to_the_bare_name_for_an_unknown_rarity():
    assert wiki_url("Doge", "") == WIKI_BASE + "Doge"


def test_wiki_url_folds_the_catalogues_fullwidth_ampersand():
    # The catalogue writes 'Kano ＆ Souma'; the wiki files the page under a plain '&'.
    assert wiki_url("Kano ＆ Souma", "Rare") == WIKI_BASE + "Kano_&_Souma_(Rare_Cat)"


def test_wiki_unit_url_titles_a_localized_region_by_its_english_name(monkeypatch):
    monkeypatch.setattr("planner.services._english_names", lambda: {77: "Droid Cat"})
    with region.using("jp"):
        assert wiki_unit_url(77, "ドロイド", "Rare") == WIKI_BASE + "Droid_Cat_(Rare_Cat)"


def test_wiki_unit_url_is_empty_for_a_unit_the_english_version_never_got(monkeypatch):
    monkeypatch.setattr("planner.services._english_names", lambda: {})
    with region.using("jp"):
        assert wiki_unit_url(999, "シロウ", "Rare") == ""


def test_wiki_unit_url_is_empty_when_the_english_name_is_still_an_id(monkeypatch):
    monkeypatch.setattr("planner.services._english_names", lambda: {788: "789-2"})
    with region.using("kr"):
        assert wiki_unit_url(788, "고양이", "Special") == ""


def test_wiki_unit_url_is_empty_when_the_english_files_never_translated_the_name(monkeypatch):
    monkeypatch.setattr("planner.services._english_names", lambda: {673: "ネコチーター"})
    with region.using("jp"):
        assert wiki_unit_url(673, "ネコチーター", "Uber Super Rare") == ""


def _tier_doc(*rows):
    """A tiers.json doc from (tier, [(unit_id, boost), ...]) rows."""
    return {
        "tiers": [
            {
                "tier": tier,
                "entries": [
                    {"name": str(uid), "unit_id": uid, "boost": boost} for uid, boost in entries
                ],
            }
            for tier, entries in rows
        ]
    }


def test_tier_badges_carry_the_units_base_placement():
    badges = tier_badges(_tier_doc(("S", [(5, None)])))
    assert badges[5] == {"tier": "S", "up": None, "up_note": "", "uid": 5}


def test_tier_badges_note_a_higher_boosted_placement():
    doc = _tier_doc(("B", [(5, None)]), ("SS", [(5, "UF")]))
    assert tier_badges(doc)[5] == {
        "tier": "B",
        "up": "SS",
        "up_note": "SS with Ultra Form",
        "uid": 5,
    }


def test_tier_badges_ignore_a_boost_that_does_not_rank_higher():
    doc = _tier_doc(("S", [(5, None)]), ("A", [(5, "UT")]))
    assert tier_badges(doc)[5] == {"tier": "S", "up": None, "up_note": "", "uid": 5}


def test_tier_badges_skip_unresolved_entries():
    assert tier_badges(_tier_doc(("S", [(None, None)]))) == {}


def test_tier_list_rows_tag_each_row_with_its_band_letter():
    rows = tier_list_rows(_tier_doc(("S+", [(5, None)])))
    assert rows[0]["band"] == "S" and rows[0]["tier"] == "S+"


def test_tier_list_rows_dim_a_base_entry_that_ranks_higher_when_boosted():
    doc = _tier_doc(("SS", [(5, "UF")]), ("B", [(5, None)]))
    rows = tier_list_rows(doc)
    dimmed = {entry["unit_id"]: entry["dimmed"] for row in rows for entry in row["entries"]}
    assert dimmed == {5: True}  # the boosted SS entry is kept, the base B one dimmed


def test_tier_list_rows_keep_a_boosted_entry_undimmed():
    doc = _tier_doc(("SS", [(5, "UF")]), ("B", [(5, None)]))
    boosted = next(e for row in tier_list_rows(doc) for e in row["entries"] if e["boost"] == "UF")
    assert boosted["dimmed"] is False


def _list_doc(*lists):
    """A tiers.json doc whose per-set lists are (path, label, category) triples."""
    return {
        "tiers": [],
        "lists": [
            {
                "path": path,
                "label": label,
                "category": category,
                "fetched": "2026-10-17",
                "tiers": [],
            }
            for path, label, category in lists
        ],
    }


def test_tier_list_index_groups_the_per_set_lists_by_category():
    doc = _list_doc(
        ("/tier-lists/base-tier-lists/dynamites", "Dynamites", "Base"),
        ("/tier-lists/base-tier-lists/nekolugas", "Nekolugas", "Base"),
        ("/tier-lists/collab-tier-lists/evangelion", "Evangelion", "Collab"),
    )
    assert tier_list_index(doc) == [
        (
            "Base",
            [
                {
                    "label": "Dynamites",
                    "slug": "base-tier-lists/dynamites",
                    "fetched": "2026-10-17",
                },
                {
                    "label": "Nekolugas",
                    "slug": "base-tier-lists/nekolugas",
                    "fetched": "2026-10-17",
                },
            ],
        ),
        (
            "Collab",
            [
                {
                    "label": "Evangelion",
                    "slug": "collab-tier-lists/evangelion",
                    "fetched": "2026-10-17",
                }
            ],
        ),
    ]


def test_tier_list_doc_finds_a_list_by_its_slug():
    doc = _list_doc(("/tier-lists/base-tier-lists/dynamites", "Dynamites", "Base"))
    assert tier_list_doc("base-tier-lists/dynamites", doc)["label"] == "Dynamites"


def test_tier_list_doc_is_none_for_an_unknown_slug():
    doc = _list_doc(("/tier-lists/base-tier-lists/dynamites", "Dynamites", "Base"))
    assert tier_list_doc("base-tier-lists/nope", doc) is None


def test_unit_stats_pairs_the_forms_with_the_quoted_level():
    doc = {"level": 30, "units": [{"id": 25, "forms": [{"hp": 1700}]}]}
    assert unit_stats(25, doc) == {"level": 30, "forms": [{"hp": 1700}]}


def test_unit_stats_is_none_for_an_unlisted_unit():
    assert unit_stats(99, {"level": 30, "units": [{"id": 25, "forms": []}]}) is None


# ---- find_cats (godfat's "Find next", scoped to picked targets) -------------


def test_pos_label_reads_a_stream_index_as_godfat_notation():
    assert _pos_label(0) == "1A"
    assert _pos_label(1) == "1B"
    assert _pos_label(214) == "108A"
    assert _pos_label(215, guaranteed=True) == "108BG"


def test_find_cats_locates_only_the_picked_targets():
    pulls = [
        TrackPull(1, "A", "Ignored Uber", U),  # not picked - skipped
        TrackPull(1, "B", "Wanted Uber", U),
        TrackPull(2, "A", "A Legend", L),
    ]
    assert find_cats({"X": pulls}, {}) == []  # nothing picked -> nothing found
    found = find_cats({"X": pulls}, {"Wanted Uber": "Uber Super Rare", "A Legend": "Legend Rare"})
    assert [(f["name"], f["rarity"], f["pos"], f["found"]) for f in found] == [
        ("Wanted Uber", "Uber Super Rare", "1B", True),
        ("A Legend", "Legend Rare", "2A", True),
    ]


def test_find_cats_reports_each_target_at_its_earliest_position():
    pulls = [TrackPull(5, "A", "Aphrodite", U), TrackPull(2, "B", "Aphrodite", U)]
    found = find_cats({"X": pulls}, {"Aphrodite": "Uber Super Rare"})
    assert len(found) == 1
    assert found[0]["pos"] == "2B"


def test_find_cats_lists_a_picked_target_that_never_rolls_as_the_ceiling():
    pulls = [TrackPull(1, "A", "Aphrodite", U)]  # the picked cat isn't here
    (miss,) = find_cats({"X": pulls}, {"Absent Uber": "Uber Super Rare"})
    # No cell to jump to: godfat's "999+" ceiling, its rarity read off the pick (no pull),
    # and index None so the template renders it unclickable.
    assert (miss["name"], miss["rarity"], miss["pos"]) == ("Absent Uber", "Uber Super Rare", "999+")
    assert miss["found"] is False
    assert miss["index"] is None
    # The ceiling tracks the roll depth actually searched.
    (deep,) = find_cats({"X": pulls}, {"Absent Uber": "Uber Super Rare"}, horizon=300)
    assert deep["pos"] == "300+"


def test_find_cats_lists_found_targets_before_the_misses():
    pulls = [TrackPull(4, "A", "Aphrodite", U)]
    found = find_cats(
        {"X": pulls}, {"Absent Uber": "Uber Super Rare", "Aphrodite": "Uber Super Rare"}
    )
    assert [(f["name"], f["found"]) for f in found] == [
        ("Aphrodite", True),  # found, at its position
        ("Absent Uber", False),  # miss, trailing as 999+
    ]


def test_find_cats_ceilings_a_wishlist_miss_like_a_picked_target():
    pulls = [TrackPull(3, "A", "On Wishlist", U)]
    found = find_cats(
        {"X": pulls},
        {},  # nothing explicitly picked
        wishlist={"On Wishlist": "Uber Super Rare", "Absent Wishlist": "Uber Super Rare"},
    )
    # With no pool given (unscoped), the found one surfaces and the missing one ceilings at
    # 999+, the same as an explicit pick - it confirms a wanted cat isn't coming.
    assert [(f["name"], f["pos"], f["found"]) for f in found] == [
        ("On Wishlist", "3A", True),
        ("Absent Wishlist", "999+", False),
    ]
    # Both stay flagged wishlist (found and miss alike), so the panel stars them apart.
    assert all(f["wishlist"] for f in found)


def test_find_cats_drops_a_wishlist_cat_the_selected_banners_cant_give():
    pulls = [TrackPull(3, "A", "In Pool", U)]
    found = find_cats(
        {"X": pulls},
        {},  # nothing explicitly picked
        wishlist={"In Pool": "Uber Super Rare", "Off Banner": "Uber Super Rare"},
        pool={"In Pool"},  # only this cat can drop on the selected banners
    )
    # "Off Banner" can't drop here, so the wishlist search skips it entirely - no 999+ flood
    # of every unowned cat you want, only the ones these banners actually offer.
    assert [(f["name"], f["pos"]) for f in found] == [("In Pool", "3A")]


def test_find_cats_ceilings_an_in_pool_wishlist_miss():
    pulls = [TrackPull(3, "A", "Rolled", U)]
    found = find_cats(
        {"X": pulls},
        {},
        wishlist={"Rolled": "Uber Super Rare", "In Pool Miss": "Uber Super Rare"},
        pool={"Rolled", "In Pool Miss"},
    )
    # "In Pool Miss" CAN drop here but doesn't in the window, so it still ceilings at 999+.
    assert [(f["name"], f["pos"], f["wishlist"]) for f in found] == [
        ("Rolled", "3A", True),
        ("In Pool Miss", "999+", True),
    ]


def test_find_cats_flags_an_off_pool_explicit_pick_as_unreachable():
    pulls = [TrackPull(3, "A", "Aphrodite", U)]
    found = find_cats(
        {"X": pulls},
        {"Absent Pick": "Legend Rare"},  # picked on purpose, not in the pool
        pool={"Aphrodite"},
    )
    # A deliberate pick no selected banner carries is kept (not dropped like the wishlist) but
    # flagged unreachable - the ⚠ row - rather than ceilinged, so it reads "not on these banners".
    assert (found[0]["name"], found[0]["found"], found[0]["unreachable"]) == (
        "Absent Pick",
        False,
        True,
    )
    assert found[0]["pos"] == ""  # no cell to jump to, so no position label


def test_find_cats_carries_the_picker_marks_and_a_removable_pk():
    pulls = [TrackPull(1, "A", "Owned Uber", U), TrackPull(1, "B", "Wished Uber", U)]
    found = find_cats(
        {"X": pulls},
        {"Owned Uber": "Uber Super Rare", "Wished Uber": "Uber Super Rare"},
        owned={"Owned Uber"},
        wishlisted={"Wished Uber"},
        pks={"Owned Uber": 7, "Wished Uber": 9},
    )
    # Each row carries the same ✓ owned / ★ wishlisted marks the picker chips show, plus its
    # Cat pk so the panel's × can drop the pick.
    marks = {f["name"]: (f["owned"], f["wanted"], f["pk"]) for f in found}
    assert marks == {"Owned Uber": (True, False, 7), "Wished Uber": (False, True, 9)}


def test_find_cats_flags_a_name_that_is_both_pick_and_wishlist_as_a_plain_target():
    pulls = [TrackPull(3, "A", "Both", U)]
    (found,) = find_cats(
        {"X": pulls}, {"Both": "Uber Super Rare"}, wishlist={"Both": "Uber Super Rare"}
    )
    # An explicit pick outranks the wishlist: no star, it's a target.
    assert found["wishlist"] is False


def test_find_cats_prefers_a_guaranteed_hit_only_when_strictly_earlier():
    pulls = [TrackPull(9, "A", "Aphrodite", U)]  # normal roll, far off
    guaranteed = {"X": [TrackPull(3, "A", "Aphrodite", U)]}  # guaranteed column, early
    found = find_cats({"X": pulls}, {"Aphrodite": "Uber Super Rare"}, guaranteed=guaranteed)
    assert (found[0]["pos"], found[0]["guaranteed"]) == ("3AG", True)
    # Skipping the guaranteed column falls back to the normal-roll position.
    skipped = find_cats(
        {"X": pulls},
        {"Aphrodite": "Uber Super Rare"},
        guaranteed=guaranteed,
        include_guaranteed=False,
    )
    assert (skipped[0]["pos"], skipped[0]["guaranteed"]) == ("9A", False)


def test_find_cats_keeps_the_plain_roll_on_a_tie():
    pulls = [TrackPull(3, "A", "A Legend", L)]
    guaranteed = {"X": [TrackPull(3, "A", "A Legend", L)]}
    found = find_cats({"X": pulls}, {"A Legend": "Legend Rare"}, guaranteed=guaranteed)
    assert found[0]["guaranteed"] is False


def _guide(*sizes):
    """Guide pages of the given sizes, unit pks numbered from 1 across them."""
    pks = iter(range(1, sum(sizes) + 1))
    return [("Rare", [SimpleNamespace(pk=next(pks)) for _ in range(size)]) for size in sizes]


def _shot(index, pages, marks=None, taken=0, name="shot.png"):
    """A screenshot of page ``index`` as the reader would report it."""
    size = len(pages[index][1])
    marks = marks if marks is not None else "O" * size
    return {
        "name": name,
        "position": index / (len(pages) - 1),
        "marks": marks.ljust(24, "."),
        "taken": taken,
    }


def test_guide_pages_start_every_rarity_on_a_fresh_page():
    units = [Unit(unit_id=i, name=f"N{i}", rarity="Normal") for i in range(3)]
    units += [Unit(unit_id=10 + i, name=f"R{i}", rarity="Rare") for i in range(25)]
    pages = guide_pages(units, [])
    assert [(rarity, len(page)) for rarity, page in pages] == [
        ("Normal", 3),
        ("Rare", 24),
        ("Rare", 1),
    ]


def test_read_guide_owns_exactly_the_unlocked_cells():
    pages = _guide(24, 2)
    shots = [_shot(0, pages, "O?" * 12), _shot(1, pages, "?O")]
    result = read_guide(shots, pages)
    assert (result.errors, result.owned) == ([], [*range(1, 24, 2), 26])


def test_read_guide_rejects_a_shot_between_our_pages():
    pages = _guide(24, 24, 2)
    shots = [_shot(0, pages), _shot(1, pages), {**_shot(2, pages), "position": 0.75}]
    assert "different number of pages" in read_guide(shots, pages).errors[0]


def test_read_guide_rejects_a_page_with_another_cell_count():
    pages = _guide(24, 2)
    shots = [_shot(0, pages), _shot(1, pages, "OOO")]
    assert "shows 3 cells where ours has 2" in read_guide(shots, pages).errors[0]


def test_read_guide_names_the_missing_pages():
    pages = _guide(24, 24, 2)
    shots = [_shot(0, pages), _shot(2, pages)]
    assert read_guide(shots, pages).errors == ["Missing 1 of 3 pages: Rare page 2 of 3."]


def test_read_guide_rejects_shots_taken_more_than_a_day_apart():
    pages = _guide(24, 2)
    shots = [_shot(0, pages), _shot(1, pages, taken=2 * 24 * 60 * 60 * 1000)]
    assert "in one go" in read_guide(shots, pages).errors[0]


def test_read_guide_rejects_two_shots_of_one_page_that_disagree():
    pages = _guide(24, 2)
    shots = [
        _shot(0, pages, name="a.png"),
        _shot(0, pages, "?" * 24, name="b.png"),
        _shot(1, pages),
    ]
    assert read_guide(shots, pages).errors == [
        "a.png and b.png are both Rare page 1 of 2 but differ."
    ]


@pytest.mark.django_db
def test_cat_carriers_reads_each_runs_own_pool_and_marks_the_first():
    Unit.objects.create(unit_id=42, name="Kasli", forms=["Kasli"])
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 90001, "Fest!"),
        _run(date(2026, 3, 1), date(2026, 3, 5), 90002, "Fest!"),
        _run(date(2026, 5, 1), date(2026, 5, 5), 90003, "Fest!"),
    ]
    pools = {90001: [7], 90002: [42, 7], 90003: [42]}
    [(uid, name, sets)] = cat_carriers([42], today=date(2026, 7, 1), events=events, pools=pools)
    [fest] = sets
    assert (uid, name, fest.title, fest.status) == (42, "Kasli", "Fest!", "past")
    assert [(run.dates.start, run.first) for run in fest.runs] == [
        (date(2026, 5, 1), False),
        (date(2026, 3, 1), True),
    ]


@pytest.mark.django_db
def test_cat_carriers_leads_with_live_sets():
    Unit.objects.create(unit_id=42, name="Kasli", forms=["Kasli"])
    events = [
        _run(date(2026, 1, 1), date(2026, 1, 5), 90001, "Old fest!"),
        _run(date(2026, 7, 1), date(2026, 7, 9), 90002, "Live fest!"),
    ]
    pools = {90001: [42], 90002: [42]}
    [(_uid, _name, sets)] = cat_carriers([42], today=date(2026, 7, 3), events=events, pools=pools)
    assert [(s.title, s.status) for s in sets] == [("Live fest!", "live"), ("Old fest!", "past")]


def _rated(uber=500, legend=30, guaranteed=False, step_up=False):
    rare = 10000 - 2500 - uber - legend
    return GachaEventRow(
        "e",
        "Fest!",
        date(2026, 1, 1),
        date(2026, 1, 5),
        1,
        rare,
        2500,
        uber,
        legend,
        guaranteed,
        step_up,
    )


def test_time_left_counts_down_to_an_upcoming_start():
    assert time_left(date(2026, 11, 27), date(2026, 11, 30), date(2026, 11, 24)) == "in 3d"


def test_time_left_counts_down_to_a_live_end():
    assert time_left(date(2026, 11, 23), date(2026, 11, 27), date(2026, 11, 25)) == "2d left"


def test_time_left_calls_the_end_date_the_last_day():
    assert time_left(date(2026, 11, 23), date(2026, 11, 27), date(2026, 11, 27)) == "last day"


def test_time_left_skips_a_run_with_no_real_end():
    assert time_left(date(2026, 11, 1), date(2030, 1, 1), date(2026, 11, 25)) == ""


def test_short_span_names_the_month_once_within_it():
    assert Run(date(2026, 11, 23), date(2026, 11, 27)).short == "Nov 23 – 27"


def test_short_span_names_both_months_across_them():
    assert Run(date(2026, 11, 30), date(2026, 12, 4)).short == "Nov 30 – Dec 4"


def test_run_rates_flag_only_better_than_usual_odds():
    rates = {r.rarity: r.up for r in run_rates(_rated(uber=900, legend=30))}
    assert rates == {
        "Rare": False,
        "Super Rare": False,
        "Uber Super Rare": True,
        "Legend Rare": False,
    }


def test_run_rates_print_fractional_percentages():
    assert [r.rate for r in run_rates(_rated(legend=60))] == ["69.4%", "25%", "5%", "0.6%"]


def test_run_pills_name_the_multi_kinds():
    assert [kind for kind, _ in run_pills(_rated(guaranteed=True, step_up=True))] == [
        "guaranteed",
        "step-up",
    ]


@pytest.mark.django_db
def test_picker_groups_list_wanted_cats_only_from_the_runs_own_pool():
    today = date(2026, 7, 1)
    events = [_run(date(2026, 7, 1), date(2026, 7, 5), 1, "Fest!")]
    banner = Banner.objects.create(name="Fest!")
    cats = []
    for unit_id, name in ((10, "In pool"), (11, "Later rerun only")):
        unit = Unit.objects.create(unit_id=unit_id, name=name)
        cat = Cat.objects.create(name=name, rarity="Uber Super Rare", unit=unit)
        cat.banners.add(banner)
        cat.wanted, cat.owned = True, False
        cats.append(cat)
    groups = dict(picker_groups(cats, today=today, events=events, pools={1: [10]}))
    assert groups["Available now"][0].wanted == ["In pool"]


@pytest.mark.django_db
def test_picker_groups_list_wanted_cats_on_past_runs_too():
    events = [_run(date(2026, 6, 1), date(2026, 6, 5), 1, "Fest!")]
    unit = Unit.objects.create(unit_id=10, name="Kasli")
    cat = Cat.objects.create(name="Kasli", rarity="Uber Super Rare", unit=unit)
    cat.banners.add(Banner.objects.create(name="Fest!"))
    cat.wanted, cat.owned = True, False
    groups = dict(picker_groups([cat], today=date(2026, 7, 1), events=events, pools={1: [10]}))
    assert groups["Past"][0].wanted == ["Kasli"]


@pytest.mark.django_db
def test_picker_groups_leave_rares_out_of_a_runs_wanted_cats():
    today = date(2026, 7, 1)
    events = [_run(date(2026, 7, 1), date(2026, 7, 5), 1, "Fest!")]
    banner = Banner.objects.create(name="Fest!")
    cats = []
    for unit_id, name, rarity in ((10, "Uber", "Uber Super Rare"), (11, "Rare", "Rare")):
        unit = Unit.objects.create(unit_id=unit_id, name=name)
        cat = Cat.objects.create(name=name, rarity=rarity, unit=unit)
        cat.banners.add(banner)
        cat.wanted, cat.owned = True, False
        cats.append(cat)
    groups = dict(picker_groups(cats, today=today, events=events, pools={1: [10, 11]}))
    assert groups["Available now"][0].wanted == ["Uber"]


def test_announced_through_skips_the_capsules_open_end():
    events = [
        _run(date(2026, 11, 1), date(2026, 12, 28), 1, "Fest!"),
        _run(date(2026, 11, 1), date(2030, 1, 1), 2, "Platinum"),
    ]
    assert announced_through(events) == "Dec 28, 2026"


def _wish_row(title, start, wanted):
    return PickerRow(title, title, Run(start, start + timedelta(days=3)), [], wanted=wanted)


def test_wishlist_runs_lists_each_wanted_cat_with_every_run_that_drops_it():
    live = _wish_row("Platinum", date(2026, 11, 20), ["Kasli"])
    later = _wish_row("Uberfest", date(2026, 12, 4), ["Kasli", "Hare"])
    assert wishlist_runs([live], [later]) == [
        ("Kasli", [(live, True), (later, False)]),
        ("Hare", [(later, False)]),
    ]


def test_wishlist_runs_name_each_banner_once_at_its_soonest_run():
    live = _wish_row("Platinum", date(2026, 11, 20), ["Kasli"])
    rerun = _wish_row("Platinum", date(2026, 11, 27), ["Kasli"])
    assert wishlist_runs([live], [rerun]) == [("Kasli", [(live, True)])]


def test_wishlist_runs_puts_a_cat_live_now_before_one_coming_sooner():
    live = _wish_row("Platinum", date(2026, 10, 16), ["Zed"])
    soon = _wish_row("Dynamites", date(2026, 11, 27), ["Akane"])
    assert [name for name, _ in wishlist_runs([live], [soon])] == ["Zed", "Akane"]


def test_wishlist_runs_is_empty_when_no_run_drops_a_wanted_cat():
    assert wishlist_runs([_wish_row("Fest", date(2026, 11, 20), [])], []) == []
