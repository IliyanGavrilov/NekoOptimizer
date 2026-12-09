import json
import urllib.error
from datetime import date

import pytest

from neko import guidedata
from neko.guidedata import missing_units, parse_guide, read_recently, resolve_names

# The page shape that matters: a preamble full of = characters before the tabber,
# then one {{CatGuide}} call per region tab.
_WIKITEXT = """==How to update==
See [{{fullurl:User:X/Archive|oldid=1}} Archive] for code.

==Units==
<onlyinclude>
<tabber>
English Version=
{{CatGuide|Cat|Tank Cat|Axe Cat}}
|-|Japanese Version=
{{CatGuide|Cat|Tank Cat}}
</tabber>
</onlyinclude>"""

_RECORDS = [
    {"id": 0, "name": "Cat"},
    {"id": 1, "name": "Tank Cat"},
    {"id": 2, "name": "Axe Cat"},
]


def test_parse_survives_the_preambles_equals_signs():
    assert parse_guide(_WIKITEXT)["en"] == ["Cat", "Tank Cat", "Axe Cat"]


def test_parse_splits_regions_at_tab_boundaries():
    assert parse_guide(_WIKITEXT)["jp"] == ["Cat", "Tank Cat"]


def test_resolve_keeps_the_guide_order():
    ids, _ = resolve_names(["Axe Cat", "Cat"], _RECORDS)
    assert ids == [2, 0]


def test_resolve_reports_unknown_names():
    ids, unmatched = resolve_names(["Cat", "Region Exclusive"], _RECORDS)
    assert (ids, unmatched) == ([0], ["Region Exclusive"])


def test_resolve_normalizes_spelling_differences():
    ids, unmatched = resolve_names(["Li’l Cat"], [{"id": 5, "name": "Li'l Cat"}])
    assert (ids, unmatched) == ([5], [])


def test_resolve_drops_duplicate_entries():
    ids, _ = resolve_names(["Cat", "Cat"], _RECORDS)
    assert ids == [0]


def _wiki(monkeypatch, tmp_path, wikitext):
    target = tmp_path / "guide_order.json"
    monkeypatch.setattr(guidedata, "GUIDE_PATH", target)
    monkeypatch.setattr(
        guidedata, "_get", lambda url, agent: json.dumps({"parse": {"wikitext": wikitext}})
    )
    monkeypatch.setattr(guidedata, "load_records", lambda region: [])
    return target


def test_refresh_keeps_the_committed_file_when_the_page_has_no_tabs(monkeypatch, tmp_path):
    target = _wiki(monkeypatch, tmp_path, "A rewritten page")
    with pytest.raises(guidedata.GuideLayoutError):
        guidedata.refresh()
    assert not target.exists()


def _guide(*ids):
    return {"regions": {"en": list(ids)}}


def test_a_named_unit_newer_than_the_guide_is_missing():
    records = [{"id": 5, "name": "Old Cat"}, {"id": 9, "name": "New Cat"}]
    assert missing_units(_guide(5), records) == ["New Cat"]


def test_an_unreleased_placeholder_is_not_missing():
    assert missing_units(_guide(5), [{"id": 9, "name": "730_1"}, {"id": 10, "name": "771-1"}]) == []


def test_an_older_unit_the_guide_leaves_out_is_not_missing():
    assert missing_units(_guide(5), [{"id": 3, "name": "Masked Cat"}]) == []


def test_a_guide_read_three_days_ago_is_recent():
    assert read_recently({"fetched": "2026-12-06"}, date(2026, 12, 9))


def test_a_guide_read_four_days_ago_is_not_recent():
    assert not read_recently({"fetched": "2026-12-05"}, date(2026, 12, 9))


def _refusals(count):
    """A wiki fetch that refuses *count* times, then serves a one-tab page."""
    calls = iter(range(count + 1))

    def fetch(url, agent):
        if next(calls) < count:
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
        return json.dumps({"parse": {"wikitext": "x"}})

    return fetch


def test_a_refused_fetch_is_retried_when_attempts_allow(monkeypatch):
    monkeypatch.setattr(guidedata.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(guidedata, "_get", _refusals(2))
    assert guidedata._wikitext(attempts=3) == "x"


def test_a_refused_fetch_gives_up_after_its_attempts(monkeypatch):
    monkeypatch.setattr(guidedata.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(guidedata, "_get", _refusals(2))
    with pytest.raises(urllib.error.HTTPError):
        guidedata._wikitext(attempts=2)
