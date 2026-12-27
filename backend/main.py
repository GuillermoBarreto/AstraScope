import calendar
import json
import logging
import math
import re
import time
import csv
import io
from http.cookiejar import CookieJar
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener, urlopen

from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

try:
    from backend.app.api.impact import router as impact_router
except (ModuleNotFoundError, ImportError):  # pragma: no cover - supports direct module execution
    from app.api.impact import router as impact_router

try:
    from backend.app.core.config import settings
    from backend.app.core.http import USER_AGENT, tls_context
    from backend.app.core.parsing import optional_float, optional_non_negative_float, optional_str
    from backend.app.data.satellite_metadata import enrich_satellite
except (ModuleNotFoundError, ImportError):  # pragma: no cover - supports direct module execution
    from app.core.config import settings
    from app.core.http import USER_AGENT, tls_context
    from app.core.parsing import optional_float, optional_non_negative_float, optional_str
    from app.data.satellite_metadata import enrich_satellite

logger = logging.getLogger(__name__)

app = FastAPI(title="AstraScope API", version="0.2.0")
app.include_router(impact_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP=active&FORMAT=json"
CELESTRAK_SATCAT_URL = "https://celestrak.org/pub/satcat.csv"
SATNOGS_URL = "https://db.satnogs.org/api/tle/?format=json"
SPACE_TRACK_LOGIN_URL = "https://www.space-track.org/ajaxauth/login"
SPACE_TRACK_GP_URL = (
    "https://www.space-track.org/basicspacedata/query/class/gp/"
    "decay_date/null-val/epoch/%3Enow-10/orderby/NORAD_CAT_ID/format/json"
)
CACHE_FILE = Path(__file__).resolve().parent / ".cache" / "active-satellites.json"
PUBLIC_CATALOG_CACHE_FILE = Path(__file__).resolve().parent / ".cache" / "public-catalog.json"
CACHE_SECONDS = 2 * 60 * 60
SATCAT_CACHE_SECONDS = 24 * 60 * 60
FAILURE_RETRY_SECONDS = 5 * 60
CELESTRAK_TIMEOUT_SECONDS = 120
CACHE_SCHEMA_VERSION = 4
last_failure_at = 0.0
last_failure_error: str | None = None
# The SATCAT sync gets its own retry gate, separate from the
# orbital one above: the two providers fail independently, so one
# being down must not suppress retries of the other.
satcat_last_failure_at = 0.0
satcat_last_failure_error: str | None = None


@app.get("/health")
@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "service": "astrascope-backend", "environment": settings.app_env}


@app.get("/")
def api_root() -> dict[str, str]:
    return {"service": "AstraScope API", "status": "online", "docs": "/docs"}


def identify_operator(name: str) -> str:
    upper = name.upper()
    if upper in {"ISS", "ISS (ZARYA)", "HST", "TERRA", "AQUA"}:
        return "NASA"
    # Tokens match as whole words, like identify_purpose does: the
    # substring check tagged "DOVETAIL-1" as Planet ("DOVE" inside
    # "DOVETAIL") and "STARLINKED-1" as SpaceX (issue #113). A pattern
    # like "SES-" matches when all of its own words appear in the name.
    words = set(re.split(r"[^A-Z0-9]+", upper))
    patterns = (
        ("SpaceX", ("STARLINK",)),
        ("Eutelsat OneWeb", ("ONEWEB",)),
        ("Amazon", ("KUIPER",)),
        ("Planet", ("FLOCK", "SKYSAT", "DOVE", "PELICAN")),
        ("Spire", ("LEMUR",)),
        ("Iridium", ("IRIDIUM",)),
        ("Globalstar", ("GLOBALSTAR",)),
        ("SES", ("O3B", "SES-")),
        ("Intelsat", ("INTELSAT",)),
        ("NASA", ("LANDSAT",)),
        ("Telesat", ("TELESAT", "LIGHTSPEED")),
        ("ICEYE", ("ICEYE",)),
        ("Capella Space", ("CAPELLA",)),
        ("BlackSky", ("GLOBAL-", "BLACKSKY")),
        ("Maxar", ("WORLDVIEW", "GEOEYE")),
        ("AST SpaceMobile", ("BLUEWALKER", "BLUESAT")),
        ("China SatNet", ("QIANFAN", "GUOWANG")),
    )
    for operator, tokens in patterns:
        for token in tokens:
            token_words = set(re.split(r"[^A-Z0-9]+", token))
            token_words.discard("")
            if token_words and token_words <= words:
                return operator
    return "Other"


def orbit_class(mean_motion: float) -> str:
    if mean_motion >= 11.25:
        return "LEO"
    if mean_motion >= 1.8:
        return "MEO"
    if 0.9 <= mean_motion <= 1.1:
        return "GEO"
    return "HEO" if mean_motion > 0 else "OTHER"


def object_type(value: Any) -> str:
    normalized = str(value or "").strip().upper().replace(" ", "_")
    return {
        "PAY": "PAYLOAD",
        "PAYLOAD": "PAYLOAD",
        "R/B": "ROCKET_BODY",
        "ROCKET BODY": "ROCKET_BODY",
        "ROCKET_BODY": "ROCKET_BODY",
        "DEB": "DEBRIS",
        "DEBRIS": "DEBRIS",
    }.get(normalized, "UNKNOWN")


def operational_status(code: Any, decay_date: Any = None) -> str:
    # A decay date of the wrong type is absent, not a decay: a dict,
    # number, or list is truthy, so it used to mark the record DECAYED
    # even though no decay date was ever given. Same for a
    # whitespace-only string — the SATCAT normalizer already strips
    # its decay date before calling, so the GP path disagreed with it
    # on the same input. Only a non-blank string counts as a decay.
    if isinstance(decay_date, str) and decay_date.strip():
        return "DECAYED"
    normalized = str(code or "").strip().upper()
    if normalized in {"+", "P", "B", "S", "X"}:
        return "ACTIVE"
    if normalized in {"-", "D"}:
        return "INACTIVE"
    return "UNKNOWN"


def identify_purpose(name: str) -> str:
    upper = name.upper()
    # ISS must match as a whole word, like identify_operator does: the
    # substring check used to tag "MISSION-1" or "DISMISS" as a crewed
    # station (same false-positive family as curated_metadata, issue #45).
    words = set(re.split(r"[^A-Z0-9]+", upper))
    if "ISS" in words:
        return "Crewed station"
    # Every other token matches as a whole word too: the substring check
    # tagged "GPSAT-1" as Navigation ("GPS" inside "GPSAT", issue #108).
    # A pattern like "SES-" or "CSS (TIANHE)" matches when all of its own
    # words appear in the name; a single-word token matches one word.
    patterns = (
        ("Broadband", ("STARLINK", "ONEWEB", "KUIPER")),
        ("Navigation", ("GPS", "GLONASS", "GALILEO", "BEIDOU", "NAVSTAR")),
        ("Weather", ("NOAA", "GOES", "METEOR", "METOP", "HIMAWARI", "FENGYUN")),
        ("Earth observation", ("LANDSAT", "SENTINEL", "FLOCK", "DOVE", "SKYSAT", "TERRA", "AQUA")),
        ("Science", ("HST", "HUBBLE", "JWST", "SWIFT", "TESS", "CHANDRA")),
        ("Communications", ("IRIDIUM", "GLOBALSTAR", "INTELSAT", "SES-", "O3B")),
        ("Crewed station", ("TIANHE", "CSS (TIANHE)")),
    )
    for purpose, tokens in patterns:
        for token in tokens:
            token_words = set(re.split(r"[^A-Z0-9]+", token))
            token_words.discard("")
            if token_words and token_words <= words:
                return purpose
    return "Other"


def _gp_float(value: Any) -> float:
    """Finite float for a GP numeric field, defaulting to 0.

    normalize() used to call float() directly, so a provider-sent "inf",
    "nan", or garbage string either sailed into the catalog (breaking JSON
    serialization and numeric filters downstream) or raised ValueError and
    dropped the whole record. optional_float already rejects all three, so
    a rejected value just means "no data", i.e. 0 here.
    """
    parsed = optional_float(value)
    return parsed if parsed is not None else 0


def _gp_int(value: Any) -> int:
    """Lenient int for a GP numeric field, defaulting to 0.

    Same shape as _gp_float: normalize() called int() directly, so a
    provider-sent "ABC" NORAD_CAT_ID raised ValueError and dropped the
    whole record (issue #75). A non-numeric id means "no data", i.e. 0
    here. Booleans are garbage like everywhere else, not 0/1. A
    non-finite float id (inf) raises OverflowError on int(), not
    ValueError, so it needs the same treatment (issue #110).
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, str) and "_" in value:
        # int("25_544") is 25544: digit grouping is a Python literal
        # spelling, not something a provider sends (issue #131). The
        # float fallback below would accept it too, so reject it here
        # and let it read as no data, like "ABC" already does.
        return 0
    if isinstance(value, float) and not value.is_integer():
        # int(25544.9) truncates to 25544: a fractional id is not the
        # truncated object's id, it is no data (issue #140). NaN and
        # inf are not integers either, so they land here too.
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        pass
    # A JSON producer may emit the id as the string "25544.0": int()
    # rejects the fraction, but the id is unambiguous — parse it as a
    # float first, like _tle_int does for real numbers. Non-finite
    # floats (inf, nan, or an overflowing exponent) still read as 0,
    # and so does a fractional one ("25544.9", issue #140): only an
    # integral value is an id.
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number) or not number.is_integer():
        return 0
    return int(number)


def _gp_epoch(value: Any) -> str:
    """A GP epoch string, or "" when it is not a parseable timestamp.

    The epoch was only stripped, so a garbage EPOCH ("not-a-date") was
    served as-is in epoch/orbitalDataUpdatedAt and rendered as an
    invalid date (issue #136). SATCAT launch/decay dates already read
    as absent when they do not parse (_satcat_date); the epoch is the
    same kind of bad data. A stamp that parses is served unchanged, so
    the provider's spelling (Z, offset, fractional seconds) never
    drifts.
    """
    text = (optional_str(value) or "").strip()
    if not text:
        return ""
    # A bare date ("2026-08-01", even with a Z) parses as midnight,
    # but an epoch carries a time of day — serving it unchanged
    # claims a midnight epoch the provider never sent. The fireball
    # and NEO parsers already reject date-only stamps; an epoch with
    # no time component is absent the same way.
    if not re.search(r"[Tt ]\d", text):
        return ""
    # fromisoformat only learned the Z designator in 3.11; spell it as
    # an offset for the check, the way the fireball/NEO parsers do.
    candidate = text[:-1] + "+00:00" if text[-1] in "Zz" else text
    try:
        datetime.fromisoformat(candidate)
    except ValueError:
        return ""
    return text


def normalize(entry: dict[str, Any], orbit_source: str = "celestrak-gp") -> dict[str, Any]:
    # A missing key used to be bypassed by an explicit null: str(None)
    # is the literal "None", so a null OBJECT_NAME produced a satellite
    # literally named "None". A non-string value is the same story —
    # str() on a dict/list makes a "{...}" garbage name — so a value of
    # the wrong type is absent here too, like optional_str already does
    # for the NeoWs normalizer (issue #69 family).
    # A whitespace-only name is absent, not a name: "   " is truthy, so
    # it used to be served as the satellite name (with a "satellite"
    # slug id) instead of falling back — the same shape the SatNOGS tle0
    # and NEO name fixes already closed in their own normalizers.
    name = (optional_str(entry.get("OBJECT_NAME")) or "").strip() or "Unknown satellite"
    norad_id = _gp_int(entry.get("NORAD_CAT_ID"))
    # A missing/zero mean motion must not fall through to 1.0: orbit_class()
    # maps 1.0 to GEO, which would mislabel records with no orbital data.
    # 0 maps to "OTHER".
    mean_motion = _gp_float(entry.get("MEAN_MOTION"))
    # A negative mean motion is not an orbit, it is bad data: the GP
    # path's "no data" is 0, so it reads as 0 and orbit_class falls back
    # to OTHER instead of serving a negative rate.
    if mean_motion < 0:
        mean_motion = 0
    # Inclination is an angle (0-180) and eccentricity runs 0 to just
    # under 1 for anything in Earth orbit: a value outside those ranges
    # is bad data, not a measurement, so it reads as 0 too — the same
    # way _gp_float already treats garbage strings.
    inclination = _gp_float(entry.get("INCLINATION"))
    if not 0 <= inclination <= 180:
        inclination = 0
    eccentricity = _gp_float(entry.get("ECCENTRICITY"))
    if not 0 <= eccentricity < 1:
        eccentricity = 0
    # RAAN, argument of pericenter, and mean anomaly are angles
    # (0-360): a value outside that range is bad data, not a
    # measurement, so it reads as 0 too — the same stance as
    # inclination above. A negative mean motion already reads as 0;
    # these three used to sail through raw.
    raan = _gp_float(entry.get("RA_OF_ASC_NODE"))
    if not 0 <= raan <= 360:
        raan = 0
    arg_pericenter = _gp_float(entry.get("ARG_OF_PERICENTER"))
    if not 0 <= arg_pericenter <= 360:
        arg_pericenter = 0
    mean_anomaly = _gp_float(entry.get("MEAN_ANOMALY"))
    if not 0 <= mean_anomaly <= 360:
        mean_anomaly = 0
    # Same strip-then-fallback as the name above: a whitespace-only
    # OBJECT_ID, EPOCH, or COUNTRY_CODE is truthy, so it used to sail
    # past the falsy fallbacks and get served as "   ".
    object_id = (optional_str(entry.get("OBJECT_ID")) or "").strip()
    epoch = _gp_epoch(entry.get("EPOCH"))
    country_code = (optional_str(entry.get("COUNTRY_CODE")) or "").strip() or "Unknown"
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "satellite"
    return enrich_satellite({
        "id": f"{slug}-{norad_id}",
        "name": name,
        "noradId": norad_id,
        "objectId": object_id or "unknown",
        "epoch": epoch,
        "inclination": inclination,
        "raan": raan,
        "eccentricity": eccentricity,
        "argPericenter": arg_pericenter,
        "meanAnomaly": mean_anomaly,
        "meanMotion": mean_motion,
        "bstar": _gp_float(entry.get("BSTAR")),
        "meanMotionDot": _gp_float(entry.get("MEAN_MOTION_DOT")),
        "meanMotionDdot": _gp_float(entry.get("MEAN_MOTION_DDOT")),
        "elementSetNo": _gp_int(entry.get("ELEMENT_SET_NO")),
        "operator": identify_operator(name),
        "orbit": orbit_class(mean_motion),
        "purpose": identify_purpose(name),
        "countryCode": country_code,
        "internationalDesignator": object_id or None,
        "objectType": object_type(entry.get("OBJECT_TYPE", "PAYLOAD")),
        # Validate the decay date the way the SATCAT path does: the raw
        # string went straight to operational_status, so any non-blank
        # garbage ("not-a-date") marked the record DECAYED. A date that
        # does not parse is absent, like a wrong-typed one already is.
        "operationalStatus": operational_status(entry.get("OPS_STATUS_CODE"), _satcat_date(entry.get("DECAY_DATE"))),
        "hasOrbitalData": True,
        "orbitalDataUpdatedAt": epoch,
        "dataSources": {"orbit": orbit_source},
        "dataQuality": "provider-supplied",
    })




def _satcat_date(value: Any) -> str | None:
    """A SATCAT date string, or None when it is not a YYYY-MM-DD date.

    The NEO normalizer already rejects unparseable approach dates; a
    SATCAT launch or decay date that does not parse is the same kind of
    bad data, and serving it would hand the frontend a garbage date
    string. A garbage decay date must not mark the record DECAYED
    either — a date that never parsed is absent, the way a wrong-typed
    one already is in operational_status.
    """
    text = (optional_str(value) or "").strip()
    if not text:
        return None
    try:
        # Serve the parsed date, not the raw text: strptime accepts
        # a non-padded "1998-11-2", which used to be served as-is
        # while the datetime form below was normalized to ISO.
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    # A full ISO datetime carries an unambiguous date part: take it, the
    # way the NEO approach-date fix does for the same shape. A string
    # that is not a date or a datetime at all still reads as no date.
    try:
        return datetime.fromisoformat(text).date().isoformat()
    except ValueError:
        return None


def normalize_satcat(entry: dict[str, Any]) -> dict[str, Any]:
    norad_id = _gp_int(entry.get("NORAD_CAT_ID"))
    # Same stance as normalize() above: a dict/list in a string field
    # used to be str()-coerced into a literal "{...}" name, owner, or
    # launch site in the public catalog. A value of the wrong type is
    # absent, not coerced.
    # Strip before the fallback: the old order stripped after it, so a
    # whitespace-only name became "" and was served as a blank catalog
    # entry instead of "Unknown object".
    name = (optional_str(entry.get("OBJECT_NAME")) or "").strip() or "Unknown object"
    launch_date = _satcat_date(entry.get("LAUNCH_DATE"))
    decay_date = _satcat_date(entry.get("DECAY_DATE"))
    # A decay before the launch contradicts itself: neither date can
    # be trusted, so both read as no data, like an apogee below the
    # perigee below. Keeping only the decay would still mark the
    # record DECAYED on a date that cannot be right; keeping only
    # the launch would guess which side upstream mistyped. Status
    # then comes from the ops code alone. Same-day is a real pair
    # (launched and decayed on one date), so only a strict
    # before counts. ISO dates compare correctly as strings.
    if launch_date is not None and decay_date is not None and decay_date < launch_date:
        launch_date = None
        decay_date = None
    status = operational_status(entry.get("OPS_STATUS_CODE"), decay_date)
    # Period, apogee, perigee, and radar cross-section are magnitudes: a
    # negative one from upstream is bad data, not a measurement, so it
    # reads as no data — the same stance the NEO and fireball normalizers
    # already take for their magnitudes. Inclination is an angle, so it
    # also has a top: anything outside 0-180 is not an orbit.
    period = optional_non_negative_float(entry.get("PERIOD"))
    inclination = optional_float(entry.get("INCLINATION"))
    if inclination is not None and not 0 <= inclination <= 180:
        inclination = None
    mean_motion = 1440 / period if period and period > 0 else None
    # A denormal-tiny period overflows the division to inf (no exception
    # for float division), and orbit_class maps inf to LEO: a nonsense
    # period must not label the record LEO. An overflowing mean motion
    # is no data, like the non-finite values optional_float rejects.
    if mean_motion is not None and not math.isfinite(mean_motion):
        mean_motion = None
    # Apogee is the orbit's farthest point and perigee its nearest: an
    # apogee below the perigee contradicts itself, so neither value can
    # be trusted and both read as no data — the record survives, just
    # without the two altitudes. An equal pair is still a measurement
    # (a circular orbit).
    apogee_km = optional_non_negative_float(entry.get("APOGEE"))
    perigee_km = optional_non_negative_float(entry.get("PERIGEE"))
    if apogee_km is not None and perigee_km is not None and apogee_km < perigee_km:
        apogee_km = None
        perigee_km = None
    catalog_type = object_type(entry.get("OBJECT_TYPE"))
    data_status = (optional_str(entry.get("DATA_STATUS_CODE")) or "").strip() or None
    return {
        "id": f"norad-{norad_id}",
        "noradId": norad_id,
        "name": name,
        "internationalDesignator": (optional_str(entry.get("OBJECT_ID")) or "").strip() or None,
        "objectType": catalog_type,
        "operationalStatus": status,
        "isActive": status == "ACTIVE",
        "countryCode": (optional_str(entry.get("OWNER")) or "").strip() or None,
        "owner": (optional_str(entry.get("OWNER")) or "").strip() or None,
        "launchDate": launch_date,
        "launchSite": (optional_str(entry.get("LAUNCH_SITE")) or "").strip() or None,
        "decayDate": decay_date,
        "orbitalPeriodMinutes": period,
        "inclination": inclination,
        "apogeeKm": apogee_km,
        "perigeeKm": perigee_km,
        "radarCrossSection": optional_non_negative_float(entry.get("RCS")),
        "orbitClass": orbit_class(mean_motion) if mean_motion else "OTHER",
        # SATCAT metadata can describe an orbit without carrying a current GP
        # element set. Only a GP join may mark a record as propagable.
        "hasOrbitalData": False,
        "dataStatus": data_status,
        "dataSources": {"catalog": "celestrak-satcat"},
        "dataQuality": "provider-supplied",
    }


def _tle_int(text: Any) -> int:
    """Parse a TLE numeric field, raising a clear error on malformed data.

    JSON numbers arrive as floats (a norad_cat_id of 25544.0): int() on
    the str() of one ("25544.0") raises, so a real number is parsed
    directly instead of going through str(). A bool is not an id
    (int(True) is 1), and a non-finite float has no int to take.
    """
    if isinstance(text, bool):
        raise ValueError("Invalid SatNOGS TLE record")
    if isinstance(text, (int, float)):
        if not math.isfinite(text):
            raise ValueError("Invalid SatNOGS TLE record")
        if isinstance(text, float) and not text.is_integer():
            # int(25544.9) truncates to 25544: a fractional id is not
            # the truncated object's id, it is a malformed record
            # (issue #142), like the string form "25544.9" already is.
            # An integral float (25544.0) is still an id.
            raise ValueError("Invalid SatNOGS TLE record")
        return int(text)
    if isinstance(text, str) and "_" in text:
        # int("25_544") parses via Python digit grouping, which no TLE
        # field uses (issue #131); it is a malformed record, like any
        # other unparseable slot.
        raise ValueError("Invalid SatNOGS TLE record")
    try:
        return int(text)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid SatNOGS TLE record") from exc


def _tle_float(text: str) -> float:
    """Parse a TLE numeric field, raising a clear error on malformed data.

    A "nan"/"inf" in a fixed-width numeric slot parses fine with float(),
    but it is not a measurement: serving it would break strict JSON
    serialization of the feed (the GP path's optional_float already
    rejects non-finite values for the same reason) and mislabel the
    orbit — an inf mean motion reads as LEO. A non-finite value is a
    malformed record, so the per-record skip in the SatNOGS fetcher
    drops it instead.
    """
    if isinstance(text, str) and "_" in text:
        # float("1_5.5") parses via Python digit grouping, which no TLE
        # field uses (issue #131); a malformed record, like the
        # non-finite case below.
        raise ValueError("Invalid SatNOGS TLE record")
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid SatNOGS TLE record") from exc
    if not math.isfinite(value):
        raise ValueError("Invalid SatNOGS TLE record")
    return value


def _tle_scientific(text: str) -> float:
    """Parse a TLE implied-decimal scientific field, e.g. " 12183-3" -> 1.2183e-4.

    TLE drag-term fields (second derivative of mean motion, BSTAR) carry no
    decimal point: the mantissa implies a leading "0." and the last two
    characters are the exponent. An all-blank field means the provider left
    it unset, which parses as 0.0.
    """
    field = text.strip()
    if not field:
        return 0.0
    if "_" in field:
        # The mantissa goes through float(), which accepts digit
        # grouping ("1218_3-3"); no TLE field is written that way
        # (issue #131), so it is a malformed record.
        raise ValueError("Invalid SatNOGS TLE record")
    sign = -1.0 if field.startswith("-") else 1.0
    # Strip one sign, not every leading sign: lstrip("+-") read a
    # double-signed slot ("+-1218-3", "--1218-3") as a clean drag
    # term. A TLE field carries at most one sign, so a second one
    # lands in the mantissa below and fails to parse there.
    digits = field[1:] if field[:1] in ("+", "-") else field
    # The format is a mantissa plus a two-digit exponent, so a field
    # shorter than three characters cannot hold both: "12" used to
    # parse as 0.0 (float("0.") is 0.0) and silently report no drag
    # for a malformed slot. It is a malformed record instead, like
    # any other unparseable TLE field.
    if len(digits) < 3:
        raise ValueError("Invalid SatNOGS TLE record")
    try:
        return sign * float(f"0.{digits[:-2]}") * (10.0 ** int(digits[-2:]))
    except (ValueError, IndexError) as exc:
        raise ValueError("Invalid SatNOGS TLE record") from exc


# Two-digit-year pivot for TLE epoch and international-designator fields: a
# year below 57 belongs to the 2000s, 57 and above to the 1900s. Kept in one
# place so tle_epoch and tle_object_id can never drift apart.
TLE_YEAR_PIVOT = 57


def tle_epoch(value: str) -> str:
    year = _tle_int(value[:2])
    full_year = 2000 + year if year < TLE_YEAR_PIVOT else 1900 + year
    day = _tle_float(value[2:])
    # Day 366 only exists in a leap year: the old 1..366 range let a
    # non-leap-year epoch roll into Jan 1 of the next year, stamping the
    # record with a plausible-looking but wrong date.
    days_in_year = 366 if calendar.isleap(full_year) else 365
    if not 1 <= day < days_in_year + 1:
        # A garbage day-of-year used to reach fromtimestamp, where a huge
        # value raised OSError (not ValueError) and killed the whole
        # SatNOGS sync instead of skipping that one record; a negative
        # one silently produced a plausible-looking prior-year date.
        raise ValueError("Invalid SatNOGS TLE epoch")
    start = datetime(full_year, 1, 1, tzinfo=timezone.utc)
    return datetime.fromtimestamp(start.timestamp() + (day - 1) * 86400, timezone.utc).isoformat()


def tle_object_id(value: str) -> str:
    compact = value.strip()
    if len(compact) < 5:
        return compact or "unknown"
    year = _tle_int(compact[:2])
    full_year = 2000 + year if year < TLE_YEAR_PIVOT else 1900 + year
    return f"{full_year}-{compact[2:5]}{compact[5:]}"


def normalize_satnogs(entry: dict[str, Any]) -> dict[str, Any]:
    line1 = str(entry.get("tle1", ""))
    line2 = str(entry.get("tle2", ""))
    if len(line1) < 69 or len(line2) < 63:
        raise ValueError("Invalid SatNOGS TLE record")
    # The "0 " prefix strip and .strip() run after the fallback, so a
    # tle0 of "0 " (or all whitespace) used to produce an empty name
    # served as "". Re-apply the fallback: an empty-after-cleaning name
    # is absent, like the non-string case above.
    name = (optional_str(entry.get("tle0")) or "Unknown satellite").removeprefix("0 ").strip() or "Unknown satellite"
    # Pass the raw value, not str() of it: a JSON float id (25544.0)
    # used to become "25544.0" and fail int(), dropping a good record.
    norad_id = _tle_int(entry.get("norad_cat_id") or line1[2:7])
    # Same stance as normalize() on the GP path: inclination is an
    # angle (0-180), RAAN, argument of pericenter, and mean anomaly
    # are angles (0-360), eccentricity runs 0 to just under 1, and
    # mean motion cannot be negative. A TLE slot holding a value
    # outside those ranges is bad data, not a measurement, so it
    # reads as 0 — the SatNOGS path's "no data" — instead of being
    # served and plotted off-orbit. (Eccentricity is already bounded
    # by the implied-decimal format, but the check keeps the two
    # normalizers from drifting apart again.)
    inclination = _tle_float(line2[8:16])
    if not 0 <= inclination <= 180:
        inclination = 0
    raan = _tle_float(line2[17:25])
    if not 0 <= raan <= 360:
        raan = 0
    # A blank eccentricity slot must not reach the implied-decimal
    # parse: float("0.") is 0.0, so it used to serve a perfectly
    # circular orbit instead of a malformed record, the way a blank
    # inclination or mean-motion slot already reads. An all-zero
    # slot is a real circular orbit and still parses below.
    eccentricity_slot = line2[26:33].strip()
    if not eccentricity_slot:
        raise ValueError("Invalid SatNOGS TLE record")
    eccentricity = _tle_float(f"0.{eccentricity_slot}")
    if not 0 <= eccentricity < 1:
        eccentricity = 0
    arg_pericenter = _tle_float(line2[34:42])
    if not 0 <= arg_pericenter <= 360:
        arg_pericenter = 0
    mean_anomaly = _tle_float(line2[43:51])
    if not 0 <= mean_anomaly <= 360:
        mean_anomaly = 0
    mean_motion = _tle_float(line2[52:63])
    if mean_motion < 0:
        mean_motion = 0
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "satellite"
    return enrich_satellite({
        "id": f"{slug}-{norad_id}",
        "name": name,
        "noradId": norad_id,
        "objectId": tle_object_id(line1[9:17]),
        "epoch": tle_epoch(line1[18:32]),
        "inclination": inclination,
        "raan": raan,
        "eccentricity": eccentricity,
        "argPericenter": arg_pericenter,
        "meanAnomaly": mean_anomaly,
        "meanMotion": mean_motion,
        # TLE line 1 carries the real drag terms (cols 34-43, 45-52, 54-61);
        # defaulting them to 0 made SatNOGS records report no drag at all.
        "bstar": _tle_scientific(line1[53:61]),
        "meanMotionDot": _tle_float(line1[33:43].strip() or "0"),
        "meanMotionDdot": _tle_scientific(line1[44:52]),
        "elementSetNo": _tle_int(line1[64:68].strip() or "0"),
        "tle1": line1,
        "tle2": line2,
        "operator": identify_operator(name),
        "orbit": orbit_class(mean_motion),
        "purpose": identify_purpose(name),
        "countryCode": "Unknown",
        "objectType": "PAYLOAD",
        "operationalStatus": "UNKNOWN",
        "internationalDesignator": tle_object_id(line1[9:17]),
        "hasOrbitalData": True,
        "dataSources": {"orbit": "satnogs"},
        "dataQuality": "provider-supplied",
    })


def _valid_orbital_record(item: Any) -> bool:
    """An orbital cache record the catalog endpoints can index: they
    read noradId and objectType directly (catalog_orbits, object
    detail), so a record missing either 500s (issue #93). The object
    detail endpoint also spreads dataSources into a merged dict, so a
    hand-seeded record with a string (or list) dataSources passed
    validation and 500ed that endpoint — same class as the catalog-side
    #93 fix. A missing dataSources is fine (the spread defaults to an
    empty dict); a present-but-not-a-dict one is not."""
    # The /satellites filters call .casefold() on name and .lower() on
    # operator/orbit, so a hand-seeded record with a non-string value
    # in one of those fields passed validation and 500ed the endpoint
    # — same class as the dataSources fix above. normalize() always
    # writes them as strings, so a present-but-not-a-string value is
    # corrupt; a missing one is fine (the filters default it to "").
    return (isinstance(item, dict)
            and isinstance(item.get("noradId"), int)
            and not isinstance(item.get("noradId"), bool)
            and "objectType" in item
            and all(item.get(field) is None or isinstance(item.get(field), str)
                    for field in ("name", "operator", "orbit"))
            and (item.get("dataSources") is None
                 or isinstance(item.get("dataSources"), dict)))


def _valid_catalog_record(item: Any) -> bool:
    """A SATCAT cache record the catalog endpoints can index: the
    filters and summary read noradId, name, objectType,
    operationalStatus, and decayDate directly (issue #93), and
    catalog_object_detail spreads dataSources into a merged dict — a
    hand-seeded record with a string (or list) dataSources passed
    validation and 500ed that endpoint, so it must be a dict too."""
    return (isinstance(item, dict)
            and isinstance(item.get("noradId"), int)
            and not isinstance(item.get("noradId"), bool)
            and isinstance(item.get("name"), str)
            and "objectType" in item
            and "operationalStatus" in item
            and "decayDate" in item
            # filter_catalog_objects indexes item["orbitClass"] for the
            # orbit filter, so a record without one passed validation
            # and then KeyErrored that endpoint — same class as the
            # dataSources check below. normalize_satcat always writes
            # it as a string.
            and isinstance(item.get("orbitClass"), str)
            and isinstance(item.get("dataSources"), dict))


def read_disk_cache() -> tuple[list[dict[str, Any]], str, str] | None:
    try:
        cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        if cached.get("schemaVersion") != CACHE_SCHEMA_VERSION:
            return None
        satellites = cached.get("satellites")
        updated_at = cached.get("updatedAt")
        upstream = cached.get("upstream")
        # The upstream label is checked against a set, and a list or dict
        # is unhashable: a hand-seeded cache with a non-string upstream
        # raised TypeError here, which the except clause below does not
        # catch, so it 500ed every endpoint that reads the cache instead
        # of reading as a miss like the other malformed-cache cases. A
        # wrong-typed upstream is absent, not a crash.
        # An empty list passes all() vacuously, but the fetchers raise
        # on zero records, so an empty cache file is corrupt: with a
        # fresh updatedAt it was served as a fresh catalog of total 0
        # instead of re-syncing (issue #134). Empty reads as a miss.
        if isinstance(satellites, list) and satellites and all(_valid_orbital_record(item) for item in satellites) and isinstance(updated_at, str) and isinstance(upstream, str) and upstream in {"celestrak", "spacetrack", "satnogs"}:
            return satellites, updated_at, upstream
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return None


def write_disk_cache(satellites: list[dict[str, Any]], updated_at: str, upstream: str) -> None:
    # Best-effort: this runs after a successful upstream sync, and a
    # read-only or full disk raising OSError here was read by the
    # callers as a provider failure, discarding the catalog that had
    # just been fetched. Log and serve the data uncached instead.
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = CACHE_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({
                "schemaVersion": CACHE_SCHEMA_VERSION,
                "satellites": satellites,
                "updatedAt": updated_at,
                "upstream": upstream,
            }),
            encoding="utf-8",
        )
        temporary.replace(CACHE_FILE)
    except OSError as exc:
        logger.warning("orbital cache write failed (%s): %s", type(exc).__name__, exc)


def read_public_catalog_cache() -> tuple[list[dict[str, Any]], str] | None:
    try:
        cached = json.loads(PUBLIC_CATALOG_CACHE_FILE.read_text(encoding="utf-8"))
        objects = cached.get("objects")
        updated_at = cached.get("updatedAt")
        # A non-dict entry (hand-seeded or corrupt cache) would crash the
        # catalog endpoints that index record keys, so treat it as a miss
        # and let the caller re-sync instead of serving a 500. The same
        # holds for a dict missing the keys those endpoints index
        # (issue #93): normalize() always writes them, so a record
        # without them is corrupt, not a sparse-but-valid entry.
        # Empty is a miss here too, for the same reason as
        # read_disk_cache above (issue #134).
        if isinstance(objects, list) and objects and all(_valid_catalog_record(item) for item in objects) and isinstance(updated_at, str):
            return objects, updated_at
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    return None


def write_public_catalog_cache(objects: list[dict[str, Any]], updated_at: str) -> None:
    # Best-effort, like write_disk_cache: a failed write must not turn
    # a successful SATCAT sync into an unavailable catalog.
    try:
        PUBLIC_CATALOG_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = PUBLIC_CATALOG_CACHE_FILE.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"objects": objects, "updatedAt": updated_at}, separators=(",", ":")),
            encoding="utf-8",
        )
        temporary.replace(PUBLIC_CATALOG_CACHE_FILE)
    except OSError as exc:
        logger.warning("public catalog cache write failed (%s): %s", type(exc).__name__, exc)


def _cache_timestamp_age(updated_at: str) -> timedelta | None:
    """Age of a cache ``updatedAt`` timestamp, treating naive stamps as UTC.

    Cache files live on disk and can be hand-seeded; subtracting an
    offset-naive datetime from an aware one raises TypeError, which would
    surface as an unhandled 500 on every catalog endpoint. Normalize naive
    stamps to UTC instead of crashing. Returns None when unparseable or
    future-dated so the caller falls through to a fresh sync.
    """
    try:
        parsed = datetime.fromisoformat(updated_at)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - parsed
    # A future stamp (hand-seeded, or written before a clock correction)
    # gives a negative age, which passes every "< TTL" freshness check:
    # the cache would count as fresh until that future instant plus the
    # TTL and no re-sync would run in between. Treat it like an
    # unparseable stamp so callers sync, serving it only as stale.
    return age if age.total_seconds() >= 0 else None


def _unique_by_norad(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One record per NORAD id, first copy wins, order kept.

    Records are keyed by noradId — the detail lookup takes the first
    match and the summary counts every copy — so a provider sending
    the same object twice served it twice under one id and inflated
    every total, disk cache included. First copy wins so the list
    agrees with the detail lookup that already picks the first.
    """
    seen: set[int] = set()
    unique = []
    for record in records:
        if record["noradId"] not in seen:
            seen.add(record["noradId"])
            unique.append(record)
    return unique


@lru_cache(maxsize=1)
def fetch_public_catalog(cache_window: int) -> tuple[list[dict[str, Any]], str]:
    del cache_window
    request = Request(
        CELESTRAK_SATCAT_URL,
        headers={"User-Agent": USER_AGENT},
    )
    with urlopen(request, timeout=CELESTRAK_TIMEOUT_SECONDS, context=tls_context()) as response:
        content = response.read().decode("utf-8-sig")
    # Skip malformed rows individually: one bad SATCAT row (e.g. a non-numeric
    # NORAD_CAT_ID) must not abort the whole sync and leave stale cache for
    # all (mirrors the per-record skips in the orbital catalog fetches).
    objects = []
    reader = csv.DictReader(io.StringIO(content))
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:
            # A field past csv's 128 KiB limit raises csv.Error from the
            # iteration itself, not from normalize_satcat — and csv.Error
            # is not a ValueError, so it escaped public_catalog's except
            # clause and 500ed every catalog endpoint. The reader resumes
            # at the next row, so skip the oversized one like the other
            # malformed rows.
            continue
        try:
            item = normalize_satcat(row)
        except (ValueError, TypeError):
            continue
        if item["noradId"] > 0:
            objects.append(item)
    objects = _unique_by_norad(objects)
    if not objects:
        raise ValueError("CelesTrak SATCAT returned no catalog records")
    updated_at = datetime.now(timezone.utc).isoformat()
    write_public_catalog_cache(objects, updated_at)
    return objects, updated_at


def public_catalog() -> tuple[list[dict[str, Any]], str, str, str | None]:
    global satcat_last_failure_at, satcat_last_failure_error
    cached = read_public_catalog_cache()
    if cached:
        age = _cache_timestamp_age(cached[1])
        if age is not None and age.total_seconds() < SATCAT_CACHE_SECONDS:
            return cached[0], cached[1], "cache", None
    # Same retry gate the orbital path arms after a primary failure:
    # without it, a failing sync (up to the 120s download timeout)
    # was retried on every catalog request before the stale copy
    # could serve. Inside the gate, serve what the failed sync
    # served — stale cache, or unavailable — with its error.
    if time.time() - satcat_last_failure_at < FAILURE_RETRY_SECONDS:
        if cached:
            return cached[0], cached[1], "stale-cache", satcat_last_failure_error
        return [], datetime.now(timezone.utc).isoformat(), "unavailable", satcat_last_failure_error
    try:
        window = int(datetime.now(timezone.utc).timestamp() // SATCAT_CACHE_SECONDS)
        objects, updated_at = fetch_public_catalog(window)
        satcat_last_failure_at = 0.0
        satcat_last_failure_error = None
        return objects, updated_at, "celestrak-satcat", None
    except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("SATCAT sync failed (%s): %s", type(exc).__name__, exc)
        satcat_last_failure_at = time.time()
        if cached:
            satcat_last_failure_error = f"{type(exc).__name__}: catalog sync failed"
            return cached[0], cached[1], "stale-cache", satcat_last_failure_error
        satcat_last_failure_error = f"{type(exc).__name__}: catalog unavailable"
        return [], datetime.now(timezone.utc).isoformat(), "unavailable", satcat_last_failure_error


@lru_cache(maxsize=1)
def fetch_catalog(cache_window: int) -> tuple[list[dict[str, Any]], str]:
    del cache_window
    request = Request(CELESTRAK_URL, headers={"User-Agent": USER_AGENT})
    with urlopen(request, timeout=CELESTRAK_TIMEOUT_SECONDS, context=tls_context()) as response:
        payload = json.load(response)
    if not isinstance(payload, list):
        # A non-list payload (e.g. an upstream error object) is malformed
        # data, not an empty catalog: raising lets fetch_primary_catalog fall
        # through to the SatNOGS fallback instead of serving an empty sync
        # labeled "celestrak" (mirrors fetch_satnogs_catalog).
        raise ValueError("CelesTrak returned an invalid catalog")
    # Skip malformed records individually: one bad record (e.g. a non-numeric
    # MEAN_MOTION) must not abort the whole sync and leave stale cache for all.
    # A record with no usable NORAD id normalizes to noradId 0 and would be
    # served under a colliding "slug-0" id: the SATCAT path already drops
    # those (noradId > 0), so the orbital path does the same.
    satellites = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            satellite = normalize(item, "celestrak-gp")
        except (ValueError, TypeError):
            continue
        if satellite["noradId"] > 0:
            satellites.append(satellite)
    satellites = _unique_by_norad(satellites)
    if not satellites:
        raise ValueError("CelesTrak returned no valid orbital records")
    updated_at = datetime.now(timezone.utc).isoformat()
    write_disk_cache(satellites, updated_at, "celestrak")
    return satellites, updated_at


@lru_cache(maxsize=1)
def fetch_satnogs_catalog(cache_window: int) -> tuple[list[dict[str, Any]], str]:
    del cache_window
    request = Request(SATNOGS_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=45, context=tls_context()) as response:
        payload = json.load(response)
    if not isinstance(payload, list):
        raise ValueError("SatNOGS returned an invalid catalog")
    satellites = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            satellite = normalize_satnogs(item)
        except (ValueError, TypeError):
            continue
        # No usable NORAD id (uncatalogued TLE) normalizes to noradId 0
        # and would be served under a colliding "slug-0" id — same rule
        # as fetch_catalog above.
        if satellite["noradId"] > 0:
            satellites.append(satellite)
    satellites = _unique_by_norad(satellites)
    if not satellites:
        raise ValueError("SatNOGS returned no valid orbital records")
    updated_at = datetime.now(timezone.utc).isoformat()
    write_disk_cache(satellites, updated_at, "satnogs")
    return satellites, updated_at


@lru_cache(maxsize=1)
def fetch_spacetrack_catalog(cache_window: int) -> tuple[list[dict[str, Any]], str]:
    del cache_window
    if not settings.has_space_track_credentials():
        raise ValueError("Space-Track credentials are not configured")

    jar = CookieJar()
    opener = build_opener(HTTPCookieProcessor(jar), HTTPSHandler(context=tls_context()))
    login_body = urlencode({
        "identity": settings.space_track_identity,
        "password": settings.space_track_password,
    }).encode("utf-8")
    login_request = Request(
        SPACE_TRACK_LOGIN_URL,
        data=login_body,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"},
    )
    with opener.open(login_request, timeout=30) as response:
        response.read()
    if not jar:
        # The login POST answered HTTP 200 but issued no session cookie, so
        # the catalog query below cannot be authenticated: fail fast with the
        # real cause instead of a misleading "no orbital records" error.
        raise ValueError("Space-Track login failed; verify the configured credentials")

    catalog_request = Request(
        SPACE_TRACK_GP_URL,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with opener.open(catalog_request, timeout=90) as response:
        payload = json.load(response)
    if not isinstance(payload, list) or not payload:
        raise ValueError("Space-Track returned no orbital records; verify the configured credentials")

    # Skip malformed records individually: one bad Space-Track record (e.g. a
    # non-numeric MEAN_MOTION) must not abort the whole sync and leave stale
    # cache for all (mirrors fetch_catalog and fetch_satnogs_catalog).
    # A record with no usable NORAD id normalizes to noradId 0 and would be
    # served under a colliding "slug-0" id — same rule as fetch_catalog.
    satellites = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        try:
            satellite = normalize(item, "space-track")
        except (ValueError, TypeError):
            continue
        if satellite["noradId"] > 0:
            satellites.append(satellite)
    satellites = _unique_by_norad(satellites)
    if not satellites:
        # Same rule as the CelesTrak and SatNOGS paths: an all-malformed
        # payload is not an empty catalog to cache and serve labeled
        # "spacetrack" — raise so fetch_primary_catalog falls through to
        # the next provider (issue #65).
        raise ValueError("Space-Track returned no valid orbital records")
    updated_at = datetime.now(timezone.utc).isoformat()
    write_disk_cache(satellites, updated_at, "spacetrack")
    return satellites, updated_at


def fetch_primary_catalog(cache_window: int) -> tuple[list[dict[str, Any]], str, str]:
    errors = []
    if settings.has_space_track_credentials():
        try:
            satellites, updated_at = fetch_spacetrack_catalog(cache_window)
            return satellites, updated_at, "spacetrack"
        except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as exc:
            logger.warning("Space-Track catalog sync failed (%s): %s", type(exc).__name__, exc)
            errors.append("Space-Track unavailable")
    try:
        satellites, updated_at = fetch_catalog(cache_window)
        return satellites, updated_at, "celestrak"
    except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("CelesTrak catalog sync failed (%s): %s", type(exc).__name__, exc)
        errors.append("CelesTrak unavailable")
    raise ValueError("; ".join(errors))


def _list_satellites_impl(
    operator: str | None,
    orbit: str | None,
    search: str | None,
    *,
    record_failure: bool,
) -> dict[str, Any]:
    """Shared /satellites fetch path behind the public endpoint.

    ``record_failure`` decides whether an upstream failure arms the 5-minute
    retry gate (module-global ``last_failure_at`` / ``last_failure_error``):
    the public endpoint records it, but internal fan-out callers such as
    catalog_orbits must not (#49) — one endpoint's failed sync should not
    suppress another endpoint's feed.
    """
    global last_failure_at, last_failure_error
    preferred_upstream = "spacetrack" if settings.has_space_track_credentials() else "celestrak"
    source = preferred_upstream
    upstream: str | None = preferred_upstream
    error = None
    cached = read_disk_cache()
    try:
        cache_window = int(datetime.now(timezone.utc).timestamp() // CACHE_SECONDS)
        if cached:
            cache_age = _cache_timestamp_age(cached[1])
        else:
            cache_age = None
        # `cache_age is not None`, not truthiness: timedelta(0) is
        # falsy, so a cache stamped exactly now used to read as no
        # cache and trigger a re-sync (public_catalog checks it
        # this way already).
        if cached and cache_age is not None and cache_age.total_seconds() < CACHE_SECONDS and cached[2] in {"celestrak", "spacetrack", "satnogs"}:
            # A cache written by the SatNOGS fallback is fresh provider data,
            # not stale: its age is still bounded by CACHE_SECONDS, and the
            # "satnogs" upstream label already tells clients where it came from.
            satellites, updated_at, upstream = cached
            source = "cache"
        elif time.time() - last_failure_at < FAILURE_RETRY_SECONDS:
            error = last_failure_error
            try:
                # The retry gate only covers the primary upstream: SatNOGS is
                # an independent provider that may succeed on retry, so try
                # it before falling back to stale cache or reporting
                # unavailable (extends #51: a stale cache must not shadow
                # live fallback data).
                satellites, updated_at = fetch_satnogs_catalog(cache_window)
                source = "satnogs"
                upstream = "satnogs"
                # The fallback served live data: drop the primary's stale
                # failure message instead of pairing a fresh response with a
                # "temporarily unavailable" error.
                error = None
            except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError):
                if cached:
                    satellites, updated_at, upstream = cached
                    source = "stale-cache"
                else:
                    satellites = []
                    updated_at = datetime.now(timezone.utc).isoformat()
                    source = "unavailable"
                    upstream = None
        else:
            satellites, updated_at, upstream = fetch_primary_catalog(cache_window)
            source = upstream
    except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as exc:
        logger.warning("Primary orbital catalog unavailable (%s): %s", type(exc).__name__, exc)
        error = "Orbital catalog providers are temporarily unavailable"
        if record_failure:
            # The retry gate is shared module state: only the endpoint that
            # owns it may arm it, so a failing internal fan-out cannot
            # suppress the public /satellites feed (#49).
            last_failure_at = time.time()
            last_failure_error = error
        if cached:
            satellites, updated_at, upstream = cached
            source = "stale-cache"
        else:
            try:
                satellites, updated_at = fetch_satnogs_catalog(cache_window)
                source = "satnogs"
                upstream = "satnogs"
                # Live fallback data: clear the primary-failure error so the
                # response does not claim providers are unavailable.
                error = None
            except (URLError, TimeoutError, json.JSONDecodeError, ValueError, OSError) as fallback_exc:
                satellites = []
                updated_at = datetime.now(timezone.utc).isoformat()
                source = "unavailable"
                upstream = None
                error = "Orbital catalog providers and fallback are temporarily unavailable"

    # Strip like the search filter below does: a pasted " SpaceX "
    # matched nothing here while search=" iss " matched, and a blank
    # or padded " all " emptied the feed instead of reading as no
    # filter. Blank after stripping is no filter, same as absent.
    operator_filter = (operator or "").strip().lower()
    if operator_filter and operator_filter != "all":
        satellites = [item for item in satellites if (item.get("operator") or "").lower() == operator_filter]
    orbit_filter = (orbit or "").strip().lower()
    if orbit_filter and orbit_filter != "all":
        satellites = [item for item in satellites if (item.get("orbit") or "").lower() == orbit_filter]
    if search:
        # Strip surrounding whitespace like filter_catalog_objects does:
        # a pasted " iss " found nothing here while /catalog/search
        # matched it. Both sides casefold: the query was already
        # casefolded, but the name side still used .lower(), so a name
        # with a ß (or other casefold-only folding) never matched — e.g.
        # searching "STRASSE" for a satellite named "Straße" (issue #106).
        query = search.casefold().strip()
        satellites = [
            item for item in satellites
            if query in (item.get("name") or "").casefold() or query in str(item.get("noradId"))
        ]

    return {
        "satellites": satellites,
        "total": len(satellites),
        "updatedAt": updated_at,
        "source": source,
        "upstream": upstream,
        "scope": "tracked" if upstream == "spacetrack" else "active",
        "error": error,
    }


@app.get("/satellites")
@app.get("/api/satellites")
def list_satellites(
    operator: str | None = Query(default=None),
    orbit: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=80),
) -> dict[str, Any]:
    return _list_satellites_impl(operator, orbit, search, record_failure=True)


def filter_catalog_objects(
    objects: list[dict[str, Any]],
    *,
    mode: str,
    object_type_filter: str | None = None,
    status: str | None = None,
    orbit: str | None = None,
    search: str | None = None,
) -> list[dict[str, Any]]:
    filtered = objects
    if mode == "active":
        filtered = [item for item in filtered if item["objectType"] == "PAYLOAD" and item["operationalStatus"] == "ACTIVE" and not item["decayDate"]]
    elif mode == "on-orbit":
        filtered = [item for item in filtered if not item["decayDate"]]
    if object_type_filter:
        filtered = [item for item in filtered if item["objectType"] == object_type_filter]
    if status:
        filtered = [item for item in filtered if item["operationalStatus"] == status]
    if orbit:
        filtered = [item for item in filtered if item["orbitClass"] == orbit]
    if search:
        query = search.casefold().strip()
        filtered = [
            item for item in filtered
            if query in item["name"].casefold()
            or query in str(item["noradId"])
            or query in str(item.get("internationalDesignator") or "").casefold()
            or query in str(item.get("owner") or "").casefold()
        ]
    return filtered


@app.get("/catalog/summary")
@app.get("/api/catalog/summary")
def catalog_summary() -> dict[str, Any]:
    objects, updated_at, source, error = public_catalog()
    counts = {
        "activePayloads": sum(item["objectType"] == "PAYLOAD" and item["operationalStatus"] == "ACTIVE" and not item["decayDate"] for item in objects),
        "inactivePayloads": sum(item["objectType"] == "PAYLOAD" and item["operationalStatus"] == "INACTIVE" and not item["decayDate"] for item in objects),
        "rocketBodies": sum(item["objectType"] == "ROCKET_BODY" and not item["decayDate"] for item in objects),
        "debris": sum(item["objectType"] == "DEBRIS" and not item["decayDate"] for item in objects),
        "unknown": sum(item["objectType"] == "UNKNOWN" and not item["decayDate"] for item in objects),
        "totalPublicCatalog": len(objects),
    }
    return {"counts": counts, "updatedAt": updated_at, "source": source, "error": error}


@app.get("/catalog/objects")
@app.get("/api/catalog/objects")
@app.get("/catalog/search")
@app.get("/api/catalog/search")
def catalog_objects(
    mode: str = Query(default="all", pattern="^(active|on-orbit|all)$"),
    type: str | None = Query(default=None, pattern="^(PAYLOAD|ROCKET_BODY|DEBRIS|UNKNOWN)$"),
    status: str | None = Query(default=None, pattern="^(ACTIVE|INACTIVE|DECAYED|UNKNOWN)$"),
    orbit: str | None = Query(default=None, pattern="^(LEO|MEO|GEO|HEO|OTHER)$"),
    search: str | None = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    objects, updated_at, source, error = public_catalog()
    filtered = filter_catalog_objects(
        objects,
        mode=mode,
        object_type_filter=type,
        status=status,
        orbit=orbit,
        search=search,
    )
    start = (page - 1) * page_size
    return {
        "objects": filtered[start:start + page_size],
        "total": len(filtered),
        "page": page,
        "pageSize": page_size,
        "pages": (len(filtered) + page_size - 1) // page_size,
        "updatedAt": updated_at,
        "source": source,
        "error": error,
    }


# Orbital-element fields a GP record may contribute to the object-detail
# response. Catalog identity and status (id, name, objectType,
# operationalStatus, launchDate, ...) always come from the SATCAT record: a
# wholesale dict merge would overwrite them with the GP feed's defaults
# ("UNKNOWN" status, "PAYLOAD" type), because upstream GP feeds carry no
# OPS_STATUS_CODE or OBJECT_TYPE columns.
ORBIT_DETAIL_FIELDS = (
    "epoch",
    "inclination",
    "raan",
    "eccentricity",
    "argPericenter",
    "meanAnomaly",
    "meanMotion",
    "bstar",
    "meanMotionDot",
    "meanMotionDdot",
    "elementSetNo",
    "orbitalDataUpdatedAt",
    "tle1",
    "tle2",
)


@app.get("/catalog/objects/{norad_id}")
@app.get("/api/catalog/objects/{norad_id}")
def catalog_object_detail(norad_id: int) -> dict[str, Any]:
    objects, updated_at, source, error = public_catalog()
    item = next((candidate for candidate in objects if candidate["noradId"] == norad_id), None)
    if item is None:
        return {"object": None, "updatedAt": updated_at, "source": source, "error": error or "Object not found"}
    cached_orbits = read_disk_cache()
    orbit_record = next((candidate for candidate in cached_orbits[0] if candidate.get("noradId") == norad_id), None) if cached_orbits else None
    merged = dict(item)
    if orbit_record:
        for field in ORBIT_DETAIL_FIELDS:
            value = orbit_record.get(field)
            if value is not None:
                merged[field] = value
    merged["hasOrbitalData"] = orbit_record is not None
    merged["dataSources"] = {**item["dataSources"], **((orbit_record or {}).get("dataSources") or {})}
    return {"object": merged, "updatedAt": updated_at, "source": source, "error": error}


@app.get("/catalog/orbits")
@app.get("/api/catalog/orbits")
def catalog_orbits(
    mode: str = Query(default="active", pattern="^(active|on-orbit)$"),
    debris: bool = Query(default=False),
    rocket_bodies: bool = Query(default=False),
) -> dict[str, Any]:
    response = _list_satellites_impl(None, None, None, record_failure=False)
    records = response["satellites"]
    if mode == "active":
        # GP/orbital records carry no OPS_STATUS_CODE column, so their
        # operationalStatus is always UNKNOWN and filtering on it would make
        # the default mode=active return zero objects. Resolve "active"
        # against the authoritative SATCAT catalog instead (same predicate as
        # filter_catalog_objects' mode="active").
        satcat_objects, _, _, _ = public_catalog()
        active_ids = {
            item["noradId"]
            for item in satcat_objects
            if item["objectType"] == "PAYLOAD"
            and item["operationalStatus"] == "ACTIVE"
            and not item["decayDate"]
        }
        records = [item for item in records if item.get("noradId") in active_ids]
    if not debris:
        records = [item for item in records if item["objectType"] != "DEBRIS"]
    if not rocket_bodies:
        records = [item for item in records if item["objectType"] != "ROCKET_BODY"]
    fields = (
        "id", "noradId", "name", "internationalDesignator", "objectType", "operationalStatus",
        "epoch", "inclination", "raan", "eccentricity", "argPericenter", "meanAnomaly",
        "meanMotion", "bstar", "meanMotionDot", "meanMotionDdot", "elementSetNo", "operator",
        "orbit", "purpose", "countryCode", "hasOrbitalData", "dataSources",
    )
    return {
        "objects": [{field: item.get(field) for field in fields} for item in records],
        "total": len(records),
        "updatedAt": response["updatedAt"],
        "source": response["source"],
        "upstream": response["upstream"],
        "scope": response["scope"],
        "error": response["error"],
    }


def _latest_timestamp(*stamps: str | None) -> str | None:
    """Latest of several cache ``updatedAt`` strings, by instant not spelling.

    max() over the raw strings mis-orders stamps that name the same instant
    differently: "2026-11-15T15:00:00-05:00" is later than
    "2026-11-15T19:30:00+00:00" but sorts first, and a "Z" suffix sorts
    after fractional seconds at the same second. Cache files can be
    hand-seeded, so parse them the way _cache_timestamp_age does (naive
    means UTC) and compare instants, returning the winner's original
    string. A stamp that won't parse loses to one that does; if none
    parse, fall back to plain string order so a garbage stamp still
    yields a deterministic answer instead of a 500.
    """
    parsed: list[tuple[datetime, str]] = []
    unparsed: list[str] = []
    for stamp in stamps:
        if not stamp:
            continue
        try:
            instant = datetime.fromisoformat(stamp)
        except ValueError:
            unparsed.append(stamp)
            continue
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        parsed.append((instant, stamp))
    if parsed:
        return max(parsed, key=lambda item: item[0])[1]
    if unparsed:
        return max(unparsed)
    return None


@app.get("/catalog/providers")
@app.get("/api/catalog/providers")
def catalog_provider_status() -> dict[str, Any]:
    orbital_cache = read_disk_cache()
    metadata_cache = read_public_catalog_cache()
    return {
        "spaceTrack": {
            "configured": settings.has_space_track_credentials(),
            "status": "healthy" if orbital_cache and orbital_cache[2] == "spacetrack" else "standby",
            "lastSuccess": orbital_cache[1] if orbital_cache and orbital_cache[2] == "spacetrack" else None,
        },
        "celestrak": {
            "configured": True,
            "status": "healthy" if orbital_cache or metadata_cache else "not-synced",
            "lastSuccess": _latest_timestamp(
                orbital_cache[1] if orbital_cache else None,
                metadata_cache[1] if metadata_cache else None,
            ),
        },
        "satnogs": {
            "configured": True,
            "status": "fallback",
            # The fallback writes the disk cache with upstream="satnogs" when
            # it serves live data, so report its last success like the other
            # providers instead of omitting it (#54).
            "lastSuccess": orbital_cache[1] if orbital_cache and orbital_cache[2] == "satnogs" else None,
        },
        "discos": {
            "configured": settings.has_discos_credentials(),
            "status": "available-on-demand" if settings.has_discos_credentials() else "disabled",
        },
    }
