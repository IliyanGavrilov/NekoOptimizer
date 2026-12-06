from datetime import date

from neko.gachadata import GachaEventRow
from neko.health import guide_problems, schedule_problems, tier_problems

TODAY = date(2026, 12, 6)


def _event(start, end):
    return GachaEventRow("1", "Banner", start, end, 1, 0, 0, 0, 0, False, False)


def _tiers(tiers=({"tier": "S"},), lists=None):
    lists = (
        [{"label": "Dynamites", "source": "s/d", "tiers": [{"tier": "S"}]}]
        if lists is None
        else lists
    )
    return {"source": "s", "tiers": list(tiers), "lists": lists}


def test_a_banner_running_today_means_the_schedule_is_live():
    assert schedule_problems("en", [_event(date(2026, 12, 1), date(2026, 12, 6))], TODAY) == []


def test_a_schedule_with_only_past_and_future_banners_is_flagged():
    events = [
        _event(date(2026, 11, 1), date(2026, 11, 30)),
        _event(date(2026, 12, 9), date(2026, 12, 20)),
    ]
    (problem,) = schedule_problems("en", events, TODAY)
    assert problem.startswith("en:")


def test_a_full_tier_document_has_no_problems():
    assert tier_problems(_tiers()) == []


def test_an_empty_cumulative_tier_list_is_flagged():
    (problem,) = tier_problems(_tiers(tiers=()))
    assert "cumulative" in problem


def test_an_empty_per_set_list_is_flagged_by_name():
    (problem,) = tier_problems(_tiers(lists=[{"label": "Dynamites", "source": "s/d", "tiers": []}]))
    assert "Dynamites" in problem


def test_a_region_with_no_guide_order_is_flagged():
    (problem,) = guide_problems({"source": "wiki", "regions": {"en": ["Cat"], "jp": []}})
    assert problem.startswith("jp:")
