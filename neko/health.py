# Content checks on the committed data: a source that answers but has stopped carrying
# what the site needs (a layout change, a mirror that froze) still fetches without error.

from collections.abc import Iterable, Mapping
from datetime import date

from neko.gachadata import GachaEventRow


def schedule_problems(region: str, events: Iterable[GachaEventRow], today: date) -> list[str]:
    """No banner running today means the schedule source stopped updating."""
    if any(event.start <= today <= event.end for event in events):
        return []

    return [f"{region}: no banner runs today - the godfat schedule stopped updating."]


def tier_problems(doc: Mapping) -> list[str]:
    """Tier lists that came back empty: the cumulative one or any per-set list."""
    found = [] if doc["tiers"] else [f"The cumulative tier list is empty ({doc['source']})."]
    found += [
        f"The {entry['label']} tier list is empty ({entry['source']})."
        for entry in doc["lists"]
        if not entry["tiers"]
    ]
    if not doc["lists"]:
        found.append("No per-set tier lists - the site nav changed.")

    return found


def guide_problems(doc: Mapping) -> list[str]:
    """Regions whose Cat Guide order resolved no units."""
    return [
        f"{region}: the Cat Guide order is empty ({doc['source']})."
        for region, order in doc["regions"].items()
        if not order
    ]
