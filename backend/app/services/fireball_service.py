import json
import math
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ..core.http import REQUEST_TIMEOUT_SECONDS, USER_AGENT, tls_context
from ..core.parsing import optional_float, optional_non_negative_float
from ..models.impact import Fireball

FIREBALL_URL = "https://ssd-api.jpl.nasa.gov/fireball.api"
# CNEOS answers any window, but a multi-year one pulls and normalizes
# every row in memory before the API filters it. Cap at a year (issue
# #101) so a stray days value can't turn one request into a huge sync.
MAX_FIREBALL_DAYS = 365

# Trailing timezone designator on an upstream timestamp: "Z" or a numeric
# offset with an optional colon and an optional minute component ("+00:00",
# "+0000", "+05"). One compiled pattern shared by normalize_fireball's
# Z-append check and its id-slug strip, so the two can never drift apart and
# leak a designator into a stable dedup id.
TZ_SUFFIX = re.compile(r"(?:Z|[+-]\d{2}(?::?\d{2})?)$", re.IGNORECASE)


def normalize_fireball(fields: list[str], row: list[Any]) -> Fireball | None:
    record = dict(zip(fields, row))
    timestamp = record.get("date")
    # Energy and impact energy are radiated energy: a negative value is
    # not a measurement, it is bad data, so it reads as no data — and
    # since both are required, the row is skipped, the way a missing
    # energy already skips it. Altitude is the same family (a fireball
    # below sea level is not a location in the sky), but it is optional,
    # so a negative reading just becomes no altitude and the row stays,
    # like the out-of-range coordinates above it.
    energy = optional_non_negative_float(record.get("energy"))
    impact_energy = optional_non_negative_float(record.get("impact-e"))
    if not isinstance(timestamp, str) or not timestamp or energy is None or impact_energy is None:
        return None
    # A numeric or dict date used to be str()-coerced into a garbage
    # dateTime like "12345Z" with a matching garbage dedup id; a
    # non-string date is malformed input, so the row is skipped instead.
    # CNEOS usually returns bare "YYYY-MM-DD HH:MM:SS" stamps, but only stamp
    # the value as UTC when it carries no timezone designator: blindly
    # appending "Z" to an already-zoned timestamp would produce malformed ISO
    # like "...ZZ" or "...+05Z" (a bare two-digit offset is a real ISO-8601
    # designator, so TZ_SUFFIX deliberately matches it too).
    # Stamps sometimes arrive with trailing whitespace: strip it first, or
    # the "Z" lands after a space ("...00 Z") and the frontend renders
    # Invalid Date. A stamp that still doesn't parse as a date is malformed
    # input too, so the row is skipped instead of normalizing into a
    # garbage dateTime.
    timestamp = timestamp.strip()
    if not timestamp:
        return None
    # Replace the space between date and time only: a stamp with a space
    # before its offset ("... 01:02:03 +00:00") used to become
    # "...T01:02:03T+00:00" and the whole row was dropped as garbage
    # (issue #102). A space before an offset (or a trailing Z) is not
    # a date/time separator, so it is left alone — replacing it would
    # turn a stamp that already carries a T
    # ("2026-08-01T01:02:03.5 +00:00") into "...03.5T+00:00".
    date_time = re.sub(r" (?![+-]|[Zz]$)", "T", timestamp, count=1)
    if not TZ_SUFFIX.search(date_time):
        date_time += "Z"
    # A fractional-seconds stamp with a spaced offset
    # ("...T01:02:03.5 +00:00") is valid ISO-8601, but fromisoformat
    # rejects the space before the offset once fractions are present, so
    # the row was dropped as garbage (issue #128). Check the parse on a
    # copy with that space removed; the served dateTime keeps the
    # upstream spelling, the way the spaced offset without fractions
    # already does (issue #102).
    parse_candidate = re.sub(r"\s+(?=[+-]|[Zz]$)", "", date_time)
    try:
        datetime.fromisoformat(parse_candidate.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    # A bare date ("2026-08-01", with or without a zone) parses above
    # as midnight, but it carries no time of day — and TZ_SUFFIX
    # matches its "-01" day as a zone offset, so the id slug below
    # ate the day ("2026-08"). CNEOS stamps always carry a time; a
    # date-only row is malformed, like a garbage stamp.
    if not re.search(r"[T ]\d", timestamp):
        return None
    latitude = optional_float(record.get("lat"))
    longitude = optional_float(record.get("lon"))
    # Use -abs(): the API sometimes already returns a signed value alongside
    # the direction flag, and multiplying an already-negative value by -1
    # would flip it into the wrong hemisphere.
    # Direction flags arrive in whatever case/whitespace the feed used
    # ("s", " S "); comparing raw strings silently dropped the flag and
    # plotted southern/western events in the wrong hemisphere.
    def _direction(value: Any) -> str:
        return value.strip().upper() if isinstance(value, str) else ""
    if latitude is not None and _direction(record.get("lat-dir")) == "S":
        latitude = -abs(latitude)
    if latitude is not None and _direction(record.get("lat-dir")) == "N":
        # The flag wins in both directions: an already-signed -10
        # flagged N used to stay -10 and plot in the southern
        # hemisphere the flag says it is not in.
        latitude = abs(latitude)
    if longitude is not None and _direction(record.get("lon-dir")) == "W":
        longitude = -abs(longitude)
    if longitude is not None and _direction(record.get("lon-dir")) == "E":
        longitude = abs(longitude)
    # A latitude outside +/-90 or a longitude outside +/-180 is not a
    # location: the feed occasionally carries a bad coordinate, and
    # serving it plots the event off the map (issue #117). Treat the bad
    # reading as no data, the way a missing coordinate already is — the
    # location string and id suffix follow from None — instead of
    # clamping it, which would invent a location. Checked after the
    # direction flags, so a flagged value is judged as served.
    if latitude is not None and not -90 <= latitude <= 90:
        latitude = None
    if longitude is not None and not -180 <= longitude <= 180:
        longitude = None
    components = [optional_float(record.get(key)) for key in ("vx", "vy", "vz")]
    # The squares can overflow to inf when the components are huge but
    # finite (1e200 each): sqrt(inf) is inf, and an inf velocity breaks
    # strict JSON serialization of the whole feed. A non-finite velocity
    # is no data, like the non-finite components optional_float rejects.
    velocity = math.sqrt(sum(value * value for value in components)) if all(value is not None for value in components) else None
    if velocity is not None and not math.isfinite(velocity):
        velocity = None
    # The hemisphere letter follows the rounded value on show, not
    # the raw sign: -0.04 renders as "0.0" at one decimal, and
    # "0.0° S, 0.0° W" claims a hemisphere the number no longer
    # supports. A value that rounds to 0.0 reads as N/E, like zero.
    def _hemisphere(value: float, positive: str, negative: str) -> str:
        return positive if value >= 0 or f"{abs(value):.1f}" == "0.0" else negative
    location = f"{abs(latitude):.1f}° {_hemisphere(latitude, 'N', 'S')}, {abs(longitude):.1f}° {_hemisphere(longitude, 'E', 'W')}" if latitude is not None and longitude is not None else None
    # Build the id from the already-normalized date_time, not the raw
    # timestamp, and strip the timezone designator with the same shared
    # TZ_SUFFIX pattern used for the Z-append check above: a designator that
    # survived that check (any TZ_SUFFIX form) must never leak into the id,
    # or ids silently drift whenever the upstream format changes.
    # Strip the slug: a space before the offset leaves one behind once the
    # designator is removed ("...T01:02:03 "), and the id is a dedup key.
    slug = TZ_SUFFIX.sub("", date_time).replace(":", "-").strip()
    # Round the coordinate suffix to 3 decimals (~100 m) and use abs() so a
    # negative latitude/longitude cannot render as a double dash
    # ("--10.0--20.0"). The id is a stable dedup key: raw float precision from
    # the upstream feed must not silently rewrite it when the formatting
    # changes (#60).
    coords = f"-{round(abs(latitude), 3)}-{round(abs(longitude), 3)}" if location else ""
    return Fireball(
        id=slug + coords,
        dateTime=date_time,
        latitude=latitude,
        longitude=longitude,
        altitudeKm=optional_non_negative_float(record.get("alt")),
        velocityKmS=velocity,
        energy=energy,
        impactEnergyKt=impact_energy,
        locationDescription=location,
    )


def fetch_fireballs(days: int, cache_window: int) -> list[Fireball]:
    """Fetch fireballs, caching per (days, cache_window).

    The day count is clamped before the cache key is built, so days=0 and
    days=1 share a single cache entry instead of duplicating identical
    upstream requests (mirrors fetch_neos in neo_service). Above a year
    the window is capped (see MAX_FIREBALL_DAYS).
    """
    return _fetch_fireballs_cached(min(max(1, days), MAX_FIREBALL_DAYS), cache_window)


@lru_cache(maxsize=32)
def _fetch_fireballs_cached(days: int, cache_window: int) -> list[Fireball]:
    del cache_window
    # Anchor the query window to UTC: date.today() is server-local and can
    # shift the requested range by a day near midnight (mirrors fetch_neos).
    start = datetime.now(timezone.utc).date() - timedelta(days=days)
    params = urlencode({"date-min": start.isoformat(), "vel-comp": "true", "sort": "-date"})
    request = Request(f"{FIREBALL_URL}?{params}", headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS, context=tls_context()) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        # A non-object payload is malformed data, not an empty feed: surfacing
        # it as a structured upstream error (like fetch_neos does) is more
        # honest than reporting a successful sync with zero fireballs.
        raise ValueError("JPL Fireball API returned malformed data")
    try:
        raw_count = payload.get("count", 0)
        # int(True) == 1, so a boolean count used to pass validation and
        # report one event from a payload that never counted any. A bool
        # is not a count (issue #109), the same way a bool is garbage in
        # every other numeric field this codebase parses.
        if isinstance(raw_count, bool):
            raise ValueError("JPL Fireball API returned malformed data")
        # int("1_0") is 10 via Python digit grouping, so an underscore
        # string count passed as the grouped number. No upstream count
        # is written that way; it is malformed, like "many" (#131
        # family — every other numeric parser here already rejects it).
        if isinstance(raw_count, str) and "_" in raw_count:
            raise ValueError("JPL Fireball API returned malformed data")
        # int() alone took a negative count at face value (-1 served
        # the rows as a good sync, -0.5 truncated to a quiet empty
        # feed) and truncated a fractional one (1.9 read as 1). A
        # count cannot be either, so both are malformed data too
        # (issue #138). An integral float (1.0) is still a count.
        if isinstance(raw_count, float) and not raw_count.is_integer():
            raise ValueError("JPL Fireball API returned malformed data")
        count = int(raw_count)
        if count < 0:
            raise ValueError("JPL Fireball API returned malformed data")
    except (TypeError, ValueError, OverflowError) as exc:
        # A non-numeric count is malformed data, not a stray error
        # escaping as an unhandled 500: keep it a structured upstream
        # error. A non-finite float count (inf) raises OverflowError on
        # int(), not ValueError, so it needs the same treatment.
        raise ValueError("JPL Fireball API returned malformed data") from exc
    fields, rows = payload.get("fields"), payload.get("data")
    if not isinstance(fields, list) or not isinstance(rows, list):
        # Validate the shape before the count==0 shortcut: a payload that
        # claims zero events but carries malformed fields/data is malformed
        # data, not a successful empty sync, and must surface as the
        # structured upstream error instead of a quiet empty feed.
        raise ValueError("JPL Fireball API returned malformed data")
    if not all(isinstance(field, str) for field in fields):
        # A non-string column name (a dict, a list) is not a column: the
        # row mapping below builds a dict from fields, and an unhashable
        # entry raises TypeError there — which the API layer does not
        # catch, so one bad column header 500ed the whole feed instead
        # of surfacing as the structured upstream error.
        raise ValueError("JPL Fireball API returned malformed data")
    if len(set(fields)) != len(fields) or not {"date", "energy", "impact-e"} <= set(fields):
        # The header was only checked to be a list of strings. An
        # empty header, or one missing a column normalize_fireball
        # requires (date/energy/impact-e), dropped every row and
        # served an empty feed as a good sync; a duplicated column
        # silently let the last copy win in the row dict. The
        # required columns have to be there exactly once — extra
        # columns and any order are fine. Checked before the
        # count==0 shortcut below, like the shape checks above: a
        # zero-count payload with a bad header is still malformed.
        raise ValueError("JPL Fireball API returned malformed data")
    if count != len(rows):
        # The count was never checked against the rows it came with:
        # count 100 with no data served a quiet empty feed as a good
        # sync, and count 1 with two rows served both. The request
        # sends no limit or pagination, so the count is the number of
        # rows sent — a disagreement is truncated/malformed data, like
        # a negative count. Compared with the raw rows, not the
        # normalized events: a row dropped locally as bad data was
        # still sent, so it still counts here.
        raise ValueError("JPL Fireball API returned malformed data")
    if count == 0:
        return []
    events = [
        event
        for row in rows
        if isinstance(row, list) and len(row) == len(fields)
        and (event := normalize_fireball(fields, row)) is not None
    ]
    # The id is a dedup key, so dedup on it: the same row sent twice
    # used to come back as two events under one id. First copy wins,
    # upstream order (newest first) is kept.
    seen: set[str] = set()
    unique = []
    for event in events:
        if event.id not in seen:
            seen.add(event.id)
            unique.append(event)
    return unique
