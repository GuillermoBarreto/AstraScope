import hashlib
import json
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..core.http import REQUEST_TIMEOUT_SECONDS, USER_AGENT, tls_context
from ..core.parsing import optional_non_negative_float, optional_str
from ..models.impact import NearEarthObject

NEOWS_URL = "https://api.nasa.gov/neo/rest/v1/feed"
# NASA's feed endpoint only accepts windows up to 7 days: anything wider
# comes back a 400. Clamp here (issue #101) so a non-API caller gets the
# same guard the API layer already applies, instead of an upstream error.
MAX_NEOS_DAYS = 7
def _as_dict(value: Any) -> dict[str, Any]:
    """Return ``value`` when it is a dict, else an empty dict.

    Upstream nested objects are sometimes null or a stray scalar instead of
    an object; calling .get() on those raises AttributeError.
    """
    return value if isinstance(value, dict) else {}


def _approach_date_time(value: Any) -> str | None:
    """A close-approach datetime string, or None when it is not one.

    NeoWs sends "2026-Aug-08 12:00"; the approach date itself is
    already parsed and rejected when unparseable, but this display
    stamp was only stripped, so a garbage string sailed through to
    the frontend, which renders it as an invalid date. A stamp that
    does not parse in any accepted shape is absent, the way the
    whitespace-only case already is — the record survives, just
    without that one stamp. The original string is served unchanged
    once it parses, so the display format never drifts.
    """
    text = (optional_str(value) or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%b-%d %H:%M", "%Y-%b-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            datetime.strptime(text, fmt)
            return text
        except ValueError:
            continue
    # An ISO datetime ("2026-08-08T12:00:00", with an optional Z or
    # offset) is a valid display stamp too: the approach date above
    # already takes the date part of one, but this stamp still read as
    # no data. A bare date has no time to display, so it stays absent.
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return None
    return text if "T" in text or " " in text else None


def _approach_instant(value: Any) -> datetime | None:
    """UTC instant of a close_approach_date_full stamp, or None.

    Only used to order same-day approaches, so an unparseable or
    missing stamp is simply unknown — the caller sorts it last for
    that day instead of dropping an approach whose date is usable.
    A naive stamp is UTC, the way NeoWs sends it. An offset stamp
    names the same instant in another zone, so it is converted
    before comparing: ordering by wall-clock time put 06:00+05:00
    (01:00Z) after 03:00Z and served the later pass as the next
    approach. The full instant is compared, not just the converted
    time of day, because an offset can push it across midnight.
    """
    text = (optional_str(value) or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%b-%d %H:%M", "%Y-%b-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_neo(entry: dict[str, Any]) -> NearEarthObject | None:
    approaches = entry.get("close_approach_data")
    if not isinstance(approaches, list) or not approaches:
        return None
    # An object can carry several approaches and they are not guaranteed
    # to arrive in date order, so the first entry is not necessarily the
    # next close approach. Use the earliest dated approach; entries
    # without a usable date cannot be ordered and are skipped.
    # Compare parsed dates, not strings: a non-padded "2026-9-2" sorts
    # after "2026-10-01" as a string even though it is earlier, and an
    # unparseable date must not win by string order either.
    dated = []
    for a in approaches:
        if not isinstance(a, dict):
            continue
        raw_date = optional_str(a.get("close_approach_date"))
        if not raw_date:
            continue
        # strptime rejects surrounding whitespace, so a padded date
        # (" 2026-09-02 ") used to drop the whole approach — and the
        # object with it when it was the only one. Strip it first, the
        # way normalize_fireball strips its timestamps.
        try:
            parsed = datetime.strptime(raw_date.strip(), "%Y-%m-%d").date()
        except ValueError:
            # An ISO datetime ("2026-08-08T12:00:00") carries an
            # unambiguous date part: take it instead of dropping the
            # approach — and the object with it when it is the only
            # one. Anything fromisoformat cannot read is still skipped.
            try:
                parsed = datetime.fromisoformat(raw_date.strip()).date()
            except ValueError:
                continue
        dated.append((parsed, a))
    if not dated:
        return None
    # Same-day approaches order by their full timestamp: date alone
    # kept upstream order, so an 18:00 pass listed before a 06:00 one
    # was served as the next approach. An unknown time sorts last for
    # its day; the date itself still decides across days.
    parsed_date, approach = min(
        dated,
        key=lambda pair: (pair[0], _approach_instant(pair[1].get("close_approach_date_full")) or datetime.max.replace(tzinfo=timezone.utc)),
    )
    # Normalize to zero-padded ISO so the feed sort in fetch_neos (which
    # compares date strings) orders these the same way.
    approach_date = parsed_date.isoformat()
    # NASA sometimes returns null (or a non-object value) for nested objects;
    # treat them as empty dicts instead of crashing with AttributeError. An
    # AttributeError here would escape impact.py's except clause as an
    # unhandled 500 for the whole feed, not a skipped record.
    diameter = _as_dict(_as_dict(entry.get("estimated_diameter")).get("kilometers"))
    velocity = _as_dict(approach.get("relative_velocity"))
    distance = _as_dict(approach.get("miss_distance"))
    # Issue #69, continued: close_approach_date went through optional_str
    # earlier, but id/name still used str(), so a dict/list id or name
    # became a "{...}" garbage string. Non-string values are absent here
    # too, and the fallback chain runs on the cleaned values only.
    # A whitespace-only id is absent, not an id: without the strip, "   "
    # was truthy, so it became the dedup key (and blocked the
    # neo_reference_id fallback) and a whitespace-only name was served
    # instead of "Unnamed object". Strip both, the way the approach
    # date above is stripped before parsing.
    raw_id = (optional_str(entry.get("id")) or "").strip() or (optional_str(entry.get("neo_reference_id")) or "").strip() or None
    raw_name = (optional_str(entry.get("name")) or "").strip() or None
    # The id is a dedup key, so it has to identify the object, not the
    # approach: falling back to the bare approach date gave every id-less,
    # unnamed object on the same date the same id (issue #104). A name
    # still identifies the object when combined with its date; with
    # neither an id nor a name there is nothing to key on, so the record
    # is skipped instead of served under a colliding date id.
    if raw_id:
        neo_id = raw_id
    elif raw_name:
        neo_id = f"{raw_name}-{approach_date}"
    else:
        return None
    # Only a real JSON true counts as hazardous: bool("false") is True,
    # so a string-valued flag from upstream used to mark an asteroid
    # hazardous. Same stance as optional_str/optional_float — a value of
    # the wrong type is absent, not coerced.
    # The id, name, and approach date above already strip, but these
    # display strings went through optional_str, which returns a
    # whitespace-only string as-is — so "   " was served as the approach
    # datetime, orbiting body, and JPL url. Strip them and treat blank
    # as absent, the same way.
    nasa_jpl_url = (optional_str(entry.get("nasa_jpl_url")) or "").strip() or None
    approach_date_time = _approach_date_time(approach.get("close_approach_date_full"))
    orbiting_body = (optional_str(approach.get("orbiting_body")) or "").strip() or None
    raw_hazardous = entry.get("is_potentially_hazardous_asteroid")
    # Diameters, speed, and miss distances are magnitudes: a negative
    # one from upstream is bad data, not a measurement, so it reads as
    # no data instead of being served (same stance as the fireball
    # coordinates, which drop out-of-range readings to None).
    diameter_min_km = optional_non_negative_float(diameter.get("estimated_diameter_min"))
    diameter_max_km = optional_non_negative_float(diameter.get("estimated_diameter_max"))
    # A minimum above the maximum is not a range, it is bad data: the
    # two ends contradict each other, so neither can be trusted and
    # both read as no data — the record survives, just without a size.
    # An equal pair is still a measurement (a zero-width range).
    if diameter_min_km is not None and diameter_max_km is not None and diameter_min_km > diameter_max_km:
        diameter_min_km = None
        diameter_max_km = None
    return NearEarthObject(
        id=neo_id,
        name=raw_name or "Unnamed object",
        nasaJplUrl=nasa_jpl_url,
        estimatedDiameterMinKm=diameter_min_km,
        estimatedDiameterMaxKm=diameter_max_km,
        potentiallyHazardous=raw_hazardous is True,
        closeApproachDate=approach_date,
        closeApproachDateTime=approach_date_time,
        relativeVelocityKmS=optional_non_negative_float(velocity.get("kilometers_per_second")),
        missDistanceKm=optional_non_negative_float(distance.get("kilometers")),
        missDistanceLunar=optional_non_negative_float(distance.get("lunar")),
        orbitingBody=orbiting_body,
    )


def _key_fingerprint(api_key: str) -> str:
    """SHA-256 fingerprint identifying an API key without exposing it.

    The raw key must never be part of the ``lru_cache`` key below: cache
    argument tuples are retained for the whole process lifetime.
    """
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def fetch_neos(days: int, api_key: str, cache_window: int) -> list[NearEarthObject]:
    """Fetch near-earth objects, caching per (days, key fingerprint, window).

    The cache key carries a SHA-256 fingerprint of the API key instead of the
    key itself, so the secret is never retained in the cache's argument tuples.
    """
    # A day count below 1 would push the end date before the start date and
    # ask NASA for an inverted range, so clamp it; above 7 days NASA
    # rejects the window outright (see MAX_NEOS_DAYS).
    return _fetch_neos_cached(min(max(1, days), MAX_NEOS_DAYS), _key_fingerprint(api_key), cache_window)


@lru_cache(maxsize=32)
def _fetch_neos_cached(days: int, key_fingerprint: str, cache_window: int) -> list[NearEarthObject]:
    del cache_window
    from ..core.config import settings  # local import: config never imports services
    api_key = settings.nasa_api_key
    if _key_fingerprint(api_key) != key_fingerprint:
        # The configured key rotated after this entry was cached: drop the
        # stale entries instead of serving them under a different key.
        _fetch_neos_cached.cache_clear()
        raise ValueError("NASA API key changed; NeoWs cache cleared, retry the request")
    # Anchor the query window to UTC: date.today() is server-local and can
    # shift the requested range by a day near midnight (every other upstream
    # window in this codebase is UTC-anchored).
    start = datetime.now(timezone.utc).date()
    params = urlencode({"start_date": start.isoformat(), "end_date": (start + timedelta(days=days - 1)).isoformat(), "api_key": api_key})
    request = Request(f"{NEOWS_URL}?{params}", headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, context=tls_context()) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        # Same guard the fireball fetcher has: a non-object payload is
        # malformed data, and .get() on it would raise AttributeError,
        # which impact.py does not catch, so it would escape as a 500
        # for the whole feed instead of the structured upstream error.
        raise ValueError("NASA NeoWs returned malformed data")
    days_payload = payload.get("near_earth_objects")
    if not isinstance(days_payload, dict):
        raise ValueError("NASA NeoWs returned malformed data")
    # element_count was never read: count 100 with no objects served a
    # quiet empty feed as a good sync, and count 0 with an object
    # served it anyway (issue #144). The request sends no limit or
    # pagination, so a present count is the number of raw entries
    # across the date buckets — raw, not normalized, since an entry
    # dropped locally as bad data was still sent. A count that is a
    # bool, negative, fractional, or non-numeric (underscores included:
    # int("1_0") is 10) is malformed the same way. A missing count is
    # left unchecked rather than read as zero: the objects themselves
    # are still validated entry by entry below.
    if "element_count" in payload:
        raw_count = payload["element_count"]
        if isinstance(raw_count, bool) or (isinstance(raw_count, str) and "_" in raw_count):
            raise ValueError("NASA NeoWs returned malformed data")
        if isinstance(raw_count, float) and not raw_count.is_integer():
            raise ValueError("NASA NeoWs returned malformed data")
        try:
            element_count = int(raw_count)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("NASA NeoWs returned malformed data") from exc
        if element_count < 0 or not all(isinstance(entries, list) for entries in days_payload.values()):
            raise ValueError("NASA NeoWs returned malformed data")
        if element_count != sum(len(entries) for entries in days_payload.values()):
            raise ValueError("NASA NeoWs returned malformed data")
    objects: list[NearEarthObject] = []
    for entries in days_payload.values():
        if not isinstance(entries, list):
            # A bucket that is not a list used to be skipped silently,
            # so {"2026-08-08": {...one object...}} read as an empty
            # feed. That is malformed data whether or not a count came
            # with it — there is no raw entry count to check it against.
            raise ValueError("NASA NeoWs returned malformed data")
        for entry in entries:
            if isinstance(entry, dict) and (normalized := normalize_neo(entry)) is not None:
                objects.append(normalized)
    # The same object can be listed under two date buckets; the id
    # is a dedup key, so serve it once. Sort first so the copy kept
    # is the earliest approach, not whichever bucket came first.
    seen: set[str] = set()
    unique = []
    for item in sorted(objects, key=lambda item: (item.closeApproachDate, item.name)):
        if item.id not in seen:
            seen.add(item.id)
            unique.append(item)
    return unique
