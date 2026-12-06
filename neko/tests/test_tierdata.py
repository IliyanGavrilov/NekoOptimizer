import pytest

from neko import tierdata
from neko.tierdata import (
    CAPSULE,
    EVERYTHING,
    UBERS,
    discover_lists,
    eligible_units,
    parse_tiers,
    resolve_names,
    tier_records,
)


def _nav(*paths):
    """The site nav's leaf links, as the per-set pages render them."""
    return "".join(
        f'<a data-navtype="1" href="{path}" data-url="{path}" data-type="1" '
        f'data-level="3">{label}</a>'
        for path, label in paths
    )


def _records(*rows):
    """Catalogue records as parse_tiers/resolve_names expect them: id, name, forms."""
    return [{"id": i, "name": name, "forms": list(forms)} for i, name, *forms in rows]


def test_parse_reads_tier_and_names():
    assert parse_tiers("<p>S: Kasli the Bane, Phono</p>") == [
        ("S", "Kasli the Bane", None),
        ("S", "Phono", None),
    ]


def test_parse_pulls_the_uf_ut_boost_off_an_entry():
    assert parse_tiers("<li>SSS: Lasvoss (UF), Miyabi (UT)</li>") == [
        ("SSS", "Lasvoss", "UF"),
        ("SSS", "Miyabi", "UT"),
    ]


def test_parse_ignores_lines_that_are_not_tier_rows():
    assert parse_tiers("<h1>Tier List</h1><p>Updated today</p>") == []


def test_parse_unescapes_html_entities_in_names():
    assert parse_tiers("<p>A: Li&#39;l Valkyrie</p>") == [("A", "Li'l Valkyrie", None)]


def test_parse_skips_script_and_style_blocks():
    page = "<style>S: Nope</style><script>SS: Nope</script><p>S: Real</p>"
    assert parse_tiers(page) == [("S", "Real", None)]


def test_parse_reads_the_per_set_pages_hyphen_separator():
    assert parse_tiers("<p>SS - Balrog, Lasvoss</p>") == [
        ("SS", "Balrog", None),
        ("SS", "Lasvoss", None),
    ]


def test_parse_reads_the_cumulative_lists_bracketed_tier():
    assert parse_tiers("<p>[S+]: Kalisa (UF)</p>") == [("S+", "Kalisa", "UF")]


def test_parse_drops_an_empty_tier():
    assert parse_tiers("<p>F - n/a</p>") == []


def test_discover_lists_reads_label_and_category_off_the_nav():
    page = _nav(("/tier-lists/base-tier-lists/dynamites", "Dynamites"))
    (entry,) = discover_lists(page)
    assert (entry.path, entry.label, entry.category) == (
        "/tier-lists/base-tier-lists/dynamites",
        "Dynamites",
        "Base",
    )


def test_discover_lists_keeps_one_entry_per_path_across_the_repeated_nav():
    link = ("/tier-lists/seasonal-tier-lists/june-bride", "June Bride")
    assert len(discover_lists(_nav(link) + _nav(link))) == 1


def test_discover_lists_scopes_each_category_to_the_units_it_can_rank():
    page = _nav(
        ("/tier-lists/collab-tier-lists/evangelion", "Evangelion"),
        ("/tier-lists/non-uber-tier-lists/crazed-cats", "Crazed Cats"),
        ("/tier-lists/base-tier-lists/nekolugas", "Nekolugas"),
    )
    assert [entry.scope for entry in discover_lists(page)] == [UBERS, EVERYTHING, CAPSULE]


def test_resolve_matches_an_exact_catalogue_name():
    records = _records((5, "Bahamut Cat"))
    assert resolve_names(["Bahamut Cat"], records) == {"Bahamut Cat": 5}


def test_resolve_matches_on_a_form_name():
    records = _records((7, "Crazed Cat", "Manic Macho Legs"))
    assert resolve_names(["Manic Macho Legs"], records) == {"Manic Macho Legs": 7}


def test_resolve_uses_the_alias_table_when_names_collide():
    # "Zeus" alone doesn't uniquely name the unit; the alias pins it to id 257.
    records = _records((257, "Thunder God Zeus"), (999, "Baby Zeus"))
    assert resolve_names(["Zeus"], records) == {"Zeus": 257}


def test_resolve_falls_back_to_a_token_subset():
    records = _records((3, "Winter General Kaihime"))
    assert resolve_names(["Winter Kaihime"], records) == {"Winter Kaihime": 3}


def test_longer_name_claims_its_unit_before_the_bare_one():
    records = _records((10, "Keiji"), (11, "Keiji Claus"))
    assert resolve_names(["Keiji", "Keiji Claus"], records) == {"Keiji": 10, "Keiji Claus": 11}


def test_resolve_leaves_an_unknown_name_out():
    assert resolve_names(["Ghost Uber"], _records((1, "Bahamut Cat"))) == {}


def _set_records(*rows):
    """Records with a gacha set: (id, name, set, *forms)."""
    return [
        {"id": i, "name": name, "set": set_name, "forms": list(forms)}
        for i, name, set_name, *forms in rows
    ]


def test_eligible_units_takes_units_with_a_gacha_set():
    records = _set_records((5, "Bahamut Cat", "The Dynamites"))
    assert eligible_units(records, {}) == {5}


def test_eligible_units_take_a_pool_mate_of_a_set_named_unit():
    # A fest column bundles set-less exclusives alongside their sets; those come along.
    records = _set_records((5, "Bahamut Cat", "The Dynamites"), (9, "Izanagi", ""))
    assert eligible_units(records, {1: [5, 9]}) == {5, 9}


def test_eligible_units_drop_a_pure_collab_pool():
    # A pool with no set-named unit is a collab banner; none of its guests qualify.
    records = _set_records((5, "Bahamut Cat", "The Dynamites"), (9, "Balrog", ""))
    assert eligible_units(records, {1: [9]}) == {5}


def test_resolve_skips_an_ineligible_unit_so_the_standard_one_wins():
    # "Balrog" is a collab guest (id 1) and the true form of a standard uber (id 2);
    # excluding the collab lets the token-subset land on the standard unit.
    records = _records((1, "Balrog"), (2, "Lesser Demon Cat", "Greater Balrog Cat"))
    assert resolve_names(["Balrog"], records, eligible={2}) == {"Balrog": 2}


def test_tier_records_keep_order_and_use_the_canonical_name():
    rows = [("S", "Baha", None), ("A", "Manic", None)]
    resolution = {"Baha": 5, "Manic": 7}
    records = _records((5, "Bahamut Cat"), (7, "Crazed Cat"))
    doc = tier_records(rows, resolution, records)
    assert doc["tiers"] == [
        {"tier": "S", "entries": [{"name": "Bahamut Cat", "unit_id": 5, "boost": None}]},
        {"tier": "A", "entries": [{"name": "Crazed Cat", "unit_id": 7, "boost": None}]},
    ]


def test_tier_records_keep_unresolved_names_with_a_null_id():
    doc = tier_records([("S", "Mystery", None)], {}, _records((5, "Bahamut Cat")))
    assert doc["tiers"] == [
        {"tier": "S", "entries": [{"name": "Mystery", "unit_id": None, "boost": None}]}
    ]


def test_tier_records_order_follows_the_tier_ranking_not_input_order():
    rows = [("A", "One", None), ("SSS", "Two", None)]
    resolution = {"One": 1, "Two": 2}
    records = _records((1, "One"), (2, "Two"))
    doc = tier_records(rows, resolution, records)
    assert [row["tier"] for row in doc["tiers"]] == ["SSS", "A"]


def test_refresh_keeps_the_committed_file_when_the_page_parses_empty(monkeypatch, tmp_path):
    target = tmp_path / "tiers.json"
    monkeypatch.setattr(tierdata, "TIERS_PATH", target)
    monkeypatch.setattr(tierdata, "_get", lambda url: b"<p>A new layout</p>")
    monkeypatch.setattr(tierdata, "load_records", lambda: [])
    monkeypatch.setattr(tierdata, "load_pools", lambda: {})
    with pytest.raises(tierdata.TierLayoutError):
        tierdata.refresh()
    assert not target.exists()
