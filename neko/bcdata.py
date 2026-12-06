import http.client
import io
import json
import tarfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from functools import cache
from pathlib import Path

from neko.catalogue import (
    Unit,
    build_catalogue,
    parse_eggs,
    parse_forms,
    parse_rarities,
    parse_sets,
)
from neko.region import DEFAULT_REGION, data_path, spec

# fieryhenry's maintained game-data mirror. The old GitHub BCData repo is archived and
# frozen at 14.7.0; this Forgejo keeps publishing each new game version as a tarball.
BCDATA_BASE = "https://git.battlecatsmodding.org/fieryhenry/BCData"
METADATA_URL = f"{BCDATA_BASE}/raw/metadata.json"

UNITS_FILE = "units.json"
# The game version the committed catalogue was read from, for the site's footer.
VERSION_FILE = "game_version.txt"


def units_path(region: str | None = None) -> Path:
    """Where one region's committed catalogue lives."""
    return data_path(UNITS_FILE, region)


def version_path(region: str | None = None) -> Path:
    """Where one region's game version note lives."""
    return data_path(VERSION_FILE, region)


@cache
def _read_version(path: Path) -> str:
    """The committed game version, memoized like the other data; "" before a fetch."""
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def load_game_version(region: str | None = None) -> str:
    """The game version one region's catalogue was read from, e.g. "15.6.1"."""
    return _read_version(version_path(region))


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def latest_version(metadata: Mapping, region: str = DEFAULT_REGION) -> str:
    """The newest published version for a region, from metadata.json."""
    return max(metadata["versions"][region], key=_version_key)


def release_url(metadata: Mapping, version: str, region: str = DEFAULT_REGION) -> str:
    """The download URL of one version's data tarball."""
    return metadata["base_url"] + metadata["versions"][region][version]


def catalogue_from_tarball(raw: bytes, region: str = DEFAULT_REGION) -> dict[int, Unit]:
    """Build the unit catalogue from a BCData version tarball (xz-compressed)."""
    locale = spec(region).locale
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:xz") as tar:
        unitbuy = _member(tar, "DataLocal/unitbuy.csv")
        rarities = parse_rarities(unitbuy)
        picture_book = _member(tar, f"resLocal/nyankoPictureBook_{locale}.csv", optional=True)
        sets = parse_sets(picture_book, region) if picture_book else {}

        forms = {}
        for unit_id in rarities:
            name = f"resLocal/Unit_Explanation{unit_id + 1}_{locale}.csv"
            text = _member(tar, name, optional=True)
            if text is not None:
                forms[unit_id] = parse_forms(text, region)

    return build_catalogue(rarities, forms, sets, parse_eggs(unitbuy))


def _member(tar: tarfile.TarFile, path: str, optional: bool = False) -> str | None:
    """Read one file out of the tarball; tarball entries are rooted at ``./``."""
    try:
        handle = tar.extractfile(f"./{path}")
    except KeyError:
        handle = None

    if handle is None:
        if optional:
            return None
        raise KeyError(path)

    return handle.read().decode("utf-8", "replace")


def catalogue_records(catalogue: Mapping[int, Unit]) -> list[dict]:
    """The catalogue as id-sorted JSON records for units.json."""
    return [
        {
            "id": unit.unit_id,
            "name": unit.name,
            "rarity": unit.rarity.value,
            "forms": list(unit.forms),
            "set": unit.set_name,
        }
        | ({"eggs": list(unit.eggs)} if unit.eggs else {})
        for unit in sorted(catalogue.values(), key=lambda unit: unit.unit_id)
    ]


# One region's schedule refresh pulls several hundred files from the same host in
# sequence, so the odd read timeout or throttle reply is routine - back off and retry
# those rather than losing the whole run to one blip. A throttle waits as long as the host
# asks, or a good deal longer than a blip: GitLab meters archive downloads per minute.
_RETRIES = 4
_RETRY_CODES = frozenset({429, 500, 502, 503, 504})
_BACKOFF = 3  # seconds, times the attempt number
_THROTTLE_BACKOFF = 30  # seconds, times the attempt number
_MAX_WAIT = 300


def _throttle_wait(error: urllib.error.HTTPError, attempt: int) -> float:
    """Seconds to wait before retrying a 429: its Retry-After, else a long backoff."""
    retry_after = (error.headers or {}).get("Retry-After", "")
    if retry_after.isdigit():
        return min(int(retry_after), _MAX_WAIT)

    return _THROTTLE_BACKOFF * attempt


def _get(url: str, user_agent: str = "Mozilla/5.0") -> bytes:
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"refusing to fetch non-HTTP URL: {url!r}")

    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    for attempt in range(1, _RETRIES + 1):
        wait = _BACKOFF * attempt
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # nosec B310
                return response.read()
        except urllib.error.HTTPError as error:
            if attempt == _RETRIES or error.code not in _RETRY_CODES:
                raise
            if error.code == 429:
                wait = _throttle_wait(error, attempt)
        except urllib.error.URLError, TimeoutError, http.client.HTTPException:
            if attempt == _RETRIES:
                raise

        time.sleep(wait)


def download_catalogue(region: str = DEFAULT_REGION) -> tuple[str, dict[int, Unit]]:
    """Fetch the newest catalogue from the live mirror; returns its version and the units."""
    metadata = json.loads(_get(METADATA_URL))
    version = latest_version(metadata, region)
    raw = _get(release_url(metadata, version, region))

    return version, catalogue_from_tarball(raw, region)


@cache
def _read(path: Path) -> list[dict]:
    """The catalogue records previously written to units.json. Memoized: the committed file
    only changes on a re-import (a fresh process), and every caller treats it read-only."""
    return json.loads(path.read_text(encoding="utf-8"))


def load_records(region: str | None = None) -> list[dict]:
    """One region's committed catalogue records."""
    return _read(units_path(region))
