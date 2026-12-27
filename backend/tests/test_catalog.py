import csv
import io
import json
import sys
import time
from urllib.error import URLError

import pytest

from fastapi.testclient import TestClient

import backend.main as main
from backend.main import _gp_int, api_root, health_check, identify_operator, identify_purpose, normalize, normalize_satcat, normalize_satnogs, object_type, operational_status, orbit_class, tle_epoch, tle_object_id
from backend.app.data.satellite_metadata import curated_metadata
from backend.app.core.config import Settings


ISS = {
    "tle0": "ISS (ZARYA)",
    "tle1": "1 25544U 98067A   26214.50635181  .00006342  00000-0  12183-3 0  9997",
    "tle2": "2 25544  51.6315  70.8679 0007172   4.7554 355.3502 15.49313226578933",
    "norad_cat_id": 25544,
}


def test_tle_year_pivot_boundary() -> None:
    # The two-digit-year pivot lives in one constant: years below 57 belong
    # to the 2000s, 57 and above to the 1900s, in both tle_epoch and
    # tle_object_id.
    epoch_56 = tle_epoch("56214.5")
    assert epoch_56.startswith("2056-")
    epoch_57 = tle_epoch("57214.5")
    assert epoch_57.startswith("1957-")
    assert tle_object_id("56067A") == "2056-067A"
    assert tle_object_id("98067A") == "1998-067A"


def test_tle_epoch_rejects_impossible_day() -> None:
    # A huge day-of-year used to raise OSError (not ValueError) and kill
    # the whole SatNOGS sync instead of skipping that one record; a
    # negative one silently produced a plausible-looking prior-year date.
    with pytest.raises(ValueError):
        tle_epoch("26999999999999")
    with pytest.raises(ValueError):
        tle_epoch("26-05.5")
    assert tle_epoch("26001.5").startswith("2026-01-01")


def test_tle_epoch_rejects_day_366_in_a_non_leap_year() -> None:
    # 2026 has 365 days: day 366 used to roll into 2027-01-01 instead of
    # being rejected, stamping the record with the wrong year.
    with pytest.raises(ValueError):
        tle_epoch("26366.5")
    assert tle_epoch("24366.5").startswith("2024-12-31")
    assert tle_epoch("26365.5").startswith("2026-12-31")


def test_normalize_satnogs_tle() -> None:
    satellite = normalize_satnogs(ISS)
    assert satellite["noradId"] == 25544
    assert satellite["objectId"] == "1998-067A"
    assert satellite["orbit"] == "LEO"
    assert satellite["purpose"] == "Crewed station"
    assert satellite["tle1"].startswith("1 25544")
    assert satellite["dataSources"]["orbit"] == "satnogs"


def test_normalize_satnogs_accepts_float_norad_id() -> None:
    # A JSON producer may emit the catalog id as a float (25544.0): the
    # old str() first turned it into "25544.0", and int() on that raises,
    # so a good record was skipped. A real number parses directly now,
    # and a non-finite one is still a malformed record.
    satellite = normalize_satnogs({**ISS, "norad_cat_id": 25544.0})
    assert satellite["noradId"] == 25544
    satellite = normalize_satnogs({**ISS, "norad_cat_id": "25544"})
    assert satellite["noradId"] == 25544
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        normalize_satnogs({**ISS, "norad_cat_id": float("inf")})
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        normalize_satnogs({**ISS, "norad_cat_id": True})


def test_normalize_satnogs_fractional_norad_id_is_malformed() -> None:
    # Issue #142: int(25544.9) truncates to 25544, so a fractional
    # SatNOGS id was served as the truncated object's id (iss-zarya-25544)
    # and passed the fetcher's noradId > 0 filter. Only an integral float
    # is an id; a fractional one is a malformed record, the way the string
    # form "25544.9" already is.
    assert normalize_satnogs({**ISS, "norad_cat_id": 25544.0})["noradId"] == 25544
    for bad_id in (25544.9, -25544.9, -0.9, "25544.9"):
        with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
            normalize_satnogs({**ISS, "norad_cat_id": bad_id})


def test_normalize_satnogs_double_signed_drag_field_is_malformed() -> None:
    # The implied-decimal parser stripped every leading sign with
    # lstrip("+-"), so a BSTAR slot of "+-1218-3" (or "--1218-3")
    # parsed as a clean drag term instead of a malformed record.
    # A TLE field carries at most one sign, the way the underscore
    # spelling already reads as malformed (#131 family).
    for slot in ("+-1218-3", "--1218-3", "++1218-3", "-+1218-3"):
        line1 = ISS["tle1"][:53] + slot + ISS["tle1"][61:]
        with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
            normalize_satnogs({**ISS, "tle1": line1})
    # A single sign, or none, still parses.
    assert normalize_satnogs(ISS)["bstar"] > 0
    line1 = ISS["tle1"][:53] + "-12183-3" + ISS["tle1"][61:]
    assert normalize_satnogs({**ISS, "tle1": line1})["bstar"] < 0


def test_normalize_satnogs_treats_non_string_name_as_absent() -> None:
    # a dict tle0 used to become a "{...}" literal satellite name; a
    # wrong-typed value is absent, like the GP/satcat normalizers do
    satellite = normalize_satnogs({**ISS, "tle0": {"name": "ISS"}})
    assert satellite["name"] == "Unknown satellite"


def test_normalize_satnogs_blank_tle0_falls_back_to_unknown() -> None:
    # The "0 " prefix strip and .strip() run after the fallback, so a
    # tle0 of "0 " (or all whitespace) used to strip to an empty name
    # served as "". An empty-after-cleaning name is absent too.
    satellite = normalize_satnogs({**ISS, "tle0": "0 "})
    assert satellite["name"] == "Unknown satellite"
    satellite = normalize_satnogs({**ISS, "tle0": "   "})
    assert satellite["name"] == "Unknown satellite"


def test_normalize_satnogs_blank_eccentricity_is_malformed() -> None:
    # Eccentricity is parsed as float(f"0.{slot.strip()}"), so a blank
    # slot became float("0.") — 0.0, a perfectly circular orbit —
    # instead of a malformed record. Every other core element
    # (inclination, RAAN, mean motion) already raises on a blank slot
    # and the record is skipped; eccentricity is no different. An
    # all-zero slot is a real circular orbit and still serves.
    line2 = ISS["tle2"][:26] + "       " + ISS["tle2"][33:]
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        normalize_satnogs({**ISS, "tle2": line2})
    assert normalize_satnogs(ISS)["eccentricity"] == pytest.approx(0.0007172)
    line2 = ISS["tle2"][:26] + "0000000" + ISS["tle2"][33:]
    assert normalize_satnogs({**ISS, "tle2": line2})["eccentricity"] == 0.0


def satcat_record(**overrides):
    record = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": "25544",
        "OBJECT_TYPE": "PAY",
        "OPS_STATUS_CODE": "+",
        "OWNER": "US",
        "LAUNCH_DATE": "1998-11-20",
        "LAUNCH_SITE": "TTMTR",
        "DECAY_DATE": "",
        "PERIOD": "92.9",
        "INCLINATION": "51.64",
        "APOGEE": "423",
        "PERIGEE": "416",
        "RCS": "399.05",
        "DATA_STATUS_CODE": "",
    }
    record.update(overrides)
    return record


def test_normalize_celestrak_satcat_with_provenance() -> None:
    item = normalize_satcat(satcat_record())
    assert item["noradId"] == 25544
    assert item["internationalDesignator"] == "1998-067A"
    assert item["objectType"] == "PAYLOAD"
    assert item["operationalStatus"] == "ACTIVE"
    assert item["dataSources"] == {"catalog": "celestrak-satcat"}


def test_normalize_satcat_treats_non_string_fields_as_absent() -> None:
    # Same family as the GP normalizer: a dict OBJECT_NAME used to be
    # str()-coerced into a catalog entry literally named
    # "{'weird': 'dict'}", and a list OWNER into "['US']". Non-string
    # values are absent, not coerced, so the record keeps its fallbacks.
    item = normalize_satcat(satcat_record(
        OBJECT_NAME={"weird": "dict"},
        OBJECT_ID=["1998-067A"],
        OWNER=["US"],
        LAUNCH_DATE={"date": "1998-11-20"},
        LAUNCH_SITE=12345,
        DECAY_DATE=["2020-01-01"],
        DATA_STATUS_CODE={"code": "x"},
    ))
    assert item["name"] == "Unknown object"
    assert item["internationalDesignator"] is None
    assert item["countryCode"] is None
    assert item["owner"] is None
    assert item["launchDate"] is None
    assert item["launchSite"] is None
    assert item["decayDate"] is None
    assert item["dataStatus"] is None
    assert item["operationalStatus"] == "ACTIVE"


def test_normalize_satcat_treats_whitespace_only_name_as_absent() -> None:
    # The strip runs after the fallback, so a whitespace-only OBJECT_NAME
    # used to strip to "" and be served as a blank catalog entry instead
    # of "Unknown object". Strip first, then fall back.
    item = normalize_satcat(satcat_record(OBJECT_NAME="   "))
    assert item["name"] == "Unknown object"
    item = normalize_satcat(satcat_record(OBJECT_NAME="  ISS (ZARYA)  "))
    assert item["name"] == "ISS (ZARYA)"


def test_normalize_satcat_reads_garbage_dates_as_no_data() -> None:
    # A launch or decay date that does not parse as YYYY-MM-DD is bad
    # data, not a date: serving it would hand the frontend a garbage
    # date string, and a garbage decay date would wrongly mark the
    # record DECAYED. It reads as no date instead, the way the NEO
    # normalizer already treats unparseable approach dates. Padded
    # real dates are stripped and kept.
    item = normalize_satcat(satcat_record(LAUNCH_DATE="not-a-date", DECAY_DATE="2020-13-45"))
    assert item["launchDate"] is None
    assert item["decayDate"] is None
    assert item["operationalStatus"] == "ACTIVE"
    item = normalize_satcat(satcat_record(LAUNCH_DATE=" 1998-11-20 ", DECAY_DATE=" 2020-01-01 "))
    assert item["launchDate"] == "1998-11-20"
    assert item["decayDate"] == "2020-01-01"
    assert item["operationalStatus"] == "DECAYED"


def test_normalize_satcat_reads_datetime_launch_and_decay_dates() -> None:
    # Same shape as the NEO approach-date fix: a full ISO datetime
    # carries an unambiguous date part, so take it instead of dropping
    # the date. Garbage still reads as no date (see the test above).
    item = normalize_satcat(satcat_record(
        LAUNCH_DATE="1998-11-20T00:00:00", DECAY_DATE="2020-01-01T12:00:00Z"))
    assert item["launchDate"] == "1998-11-20"
    assert item["decayDate"] == "2020-01-01"
    assert item["operationalStatus"] == "DECAYED"


def test_normalize_satcat_tiny_period_is_not_leo() -> None:
    # 1440 / 1e-320 overflows to inf (float division raises nothing),
    # and orbit_class maps inf to LEO: a nonsense period used to label
    # the record LEO. An overflowing mean motion is no data, so the
    # record falls back to OTHER; the raw period itself is kept.
    item = normalize_satcat(satcat_record(PERIOD="1e-320"))
    assert item["orbitalPeriodMinutes"] == 1e-320
    assert item["orbitClass"] == "OTHER"


def test_normalize_satcat_treats_negative_magnitudes_as_no_data() -> None:    # Period, apogee, perigee, and radar cross-section are magnitudes: a
    # negative value from upstream is bad data, not a measurement. It
    # reads as no data, the way the NEO and fireball normalizers already
    # treat negative magnitudes — the record survives, just without that
    # one number. Inclination is an angle, so anything outside 0-180 is
    # the same story. Zero is not negative and still parses.
    item = normalize_satcat(satcat_record(
        PERIOD="-92.9", INCLINATION="-51.64", APOGEE="-423", PERIGEE="-416", RCS="-399.05",
    ))
    assert item["orbitalPeriodMinutes"] is None
    assert item["inclination"] is None
    assert item["apogeeKm"] is None
    assert item["perigeeKm"] is None
    assert item["radarCrossSection"] is None
    assert item["orbitClass"] == "OTHER"
    item = normalize_satcat(satcat_record(INCLINATION="190"))
    assert item["inclination"] is None
    item = normalize_satcat(satcat_record(
        PERIOD="0", INCLINATION="180", APOGEE="0", PERIGEE="0", RCS="0",
    ))
    assert item["orbitalPeriodMinutes"] == 0
    assert item["inclination"] == 180
    assert item["apogeeKm"] == 0
    assert item["perigeeKm"] == 0
    assert item["radarCrossSection"] == 0


def test_normalize_satcat_reads_inverted_apsides_as_no_data() -> None:
    # Apogee is the farthest point of the orbit and perigee the
    # nearest: an apogee below the perigee contradicts itself, so
    # neither value can be trusted and both read as no data. The
    # record survives, just without the two altitudes. An equal pair
    # is still a measurement (a circular orbit).
    item = normalize_satcat(satcat_record(APOGEE="400", PERIGEE="423"))
    assert item["apogeeKm"] is None
    assert item["perigeeKm"] is None
    item = normalize_satcat(satcat_record(APOGEE="423", PERIGEE="423"))
    assert item["apogeeKm"] == 423
    assert item["perigeeKm"] == 423
    item = normalize_satcat(satcat_record())
    assert item["apogeeKm"] == 423
    assert item["perigeeKm"] == 416


def test_object_type_and_status_classification() -> None:
    assert object_type("PAY") == "PAYLOAD"
    assert object_type("R/B") == "ROCKET_BODY"
    assert object_type("DEB") == "DEBRIS"
    assert object_type("something new") == "UNKNOWN"
    assert operational_status("-") == "INACTIVE"
    assert operational_status("+", "2020-01-01") == "DECAYED"


def test_gp_normalization_preserves_six_digit_norad_id_and_source() -> None:
    item = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    assert item["noradId"] == 100123
    assert item["dataSources"]["orbit"] == "space-track"


def test_gp_normalization_treats_out_of_range_angles_as_no_data() -> None:
    # RAAN, argument of pericenter, and mean anomaly are angles
    # (0-360): a value outside that range is bad data, not a
    # measurement, so it reads as 0 — the same stance normalize()
    # already takes for inclination (0-180) and eccentricity (0-1).
    # A provider value inside the range is untouched.
    item = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "RA_OF_ASC_NODE": 720,
        "ARG_OF_PERICENTER": -30,
        "MEAN_ANOMALY": 361,
        "OBJECT_TYPE": "PAYLOAD",
    })
    assert item["raan"] == 0
    assert item["argPericenter"] == 0
    assert item["meanAnomaly"] == 0
    item = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "RA_OF_ASC_NODE": 359.9,
        "ARG_OF_PERICENTER": 0,
        "MEAN_ANOMALY": 360,
        "OBJECT_TYPE": "PAYLOAD",
    })
    assert item["raan"] == 359.9
    assert item["argPericenter"] == 0
    assert item["meanAnomaly"] == 360


def test_gp_int_rejects_non_finite_float_ids() -> None:
    # Issue #110: int(float("inf")) raises OverflowError, not ValueError,
    # so a non-finite NORAD_CAT_ID used to drop the whole record instead
    # of reading as "no data" (0), like the garbage-string case.
    assert _gp_int(float("inf")) == 0
    assert _gp_int(float("-inf")) == 0
    assert _gp_int(float("nan")) == 0
    assert _gp_int("ABC") == 0
    assert _gp_int(True) == 0
    assert _gp_int(100123) == 100123
    item = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": float("inf"),
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    assert item["noradId"] == 0


def test_gp_int_accepts_decimal_string_ids() -> None:
    # A JSON producer may emit the catalog id as the string "25544.0":
    # int() rejects the fraction, so the record dropped even though the
    # id is unambiguous — parse it as a float first, like _tle_int does
    # for real numbers. Garbage and non-finite values still read as 0.
    assert _gp_int("25544.0") == 25544
    assert _gp_int("25544") == 25544
    assert _gp_int(25544.0) == 25544
    assert _gp_int("1e400") == 0
    assert _gp_int("nan") == 0
    item = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": "25544.0",
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    assert item["noradId"] == 25544


def test_gp_int_fractional_id_is_no_data_not_a_truncated_id() -> None:
    # Issue #140: "25544.0" is an unambiguous id, but 25544.9 is not
    # 25544 — int() truncated it (and the float fallback did the same
    # for the string), so a malformed record was served as the ISS
    # instead of reading as no data and being dropped by the
    # noradId > 0 filter, the way "ABC" already is.
    assert _gp_int(25544.9) == 0
    assert _gp_int("25544.9") == 0
    assert _gp_int(-25544.9) == 0
    assert _gp_int(25544.0) == 25544
    item = normalize({
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544.9,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    assert item["noradId"] == 0
    assert normalize_satcat(satcat_record(NORAD_CAT_ID="25544.9"))["noradId"] == 0


def test_metadata_without_current_elements_is_not_propagable() -> None:
    item = normalize_satcat(satcat_record(DATA_STATUS_CODE="NCE", PERIOD=""))
    assert item["hasOrbitalData"] is False
    assert item["orbitalPeriodMinutes"] is None


def test_catalog_deduplication_identity_is_norad_not_name() -> None:
    records = [normalize_satcat(satcat_record()), normalize_satcat(satcat_record(NORAD_CAT_ID="99999"))]
    assert len({item["noradId"] for item in records}) == 2


def test_catalog_search_and_filters_use_supported_metadata() -> None:
    records = [
        normalize_satcat(satcat_record()),
        normalize_satcat(satcat_record(OBJECT_NAME="TEST R/B", OBJECT_ID="2020-001B", NORAD_CAT_ID="45000", OBJECT_TYPE="R/B", OPS_STATUS_CODE="-")),
    ]
    assert main.filter_catalog_objects(records, mode="all", search="1998-067A")[0]["noradId"] == 25544
    assert main.filter_catalog_objects(records, mode="all", object_type_filter="ROCKET_BODY")[0]["noradId"] == 45000


def test_satellites_search_ignores_surrounding_whitespace(monkeypatch) -> None:
    # A search pasted with surrounding spaces (" iss ") found nothing on
    # /satellites while /catalog/search strips the query first. Strip it
    # here too so both endpoints agree.
    from datetime import datetime, timezone
    fresh_stamp = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        main, "read_disk_cache",
        lambda: ([normalize_satcat(satcat_record())], fresh_stamp, "celestrak"),
    )
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    response = main.list_satellites(operator=None, orbit=None, search=" iss ")

    assert response["total"] == 1
    assert response["satellites"][0]["noradId"] == 25544


def test_satellites_search_casefolds_names(monkeypatch) -> None:
    # Issue #106: the query was casefolded but the name side used
    # .lower(), so "STRASSE" never matched a satellite named "Straße"
    # ("ß".casefold() == "ss", while "ß".lower() == "ß").
    from datetime import datetime, timezone
    fresh_stamp = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        main, "read_disk_cache",
        lambda: ([normalize_satcat(satcat_record(OBJECT_NAME="Straße-1"))],
                 fresh_stamp, "celestrak"),
    )
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    response = main.list_satellites(operator=None, orbit=None, search="STRASSE")

    assert response["total"] == 1
    assert response["satellites"][0]["name"] == "Straße-1"


def test_catalog_pagination_and_page_size_validation(monkeypatch) -> None:
    records = [normalize_satcat(satcat_record(NORAD_CAT_ID=str(1000 + index), OBJECT_NAME=f"OBJECT {index}")) for index in range(5)]
    monkeypatch.setattr(main, "public_catalog", lambda: (records, "2026-08-29T00:00:00Z", "cache", None))
    client = TestClient(main.app)
    response = client.get("/catalog/objects?page=2&page_size=2")
    assert response.status_code == 200
    assert [item["noradId"] for item in response.json()["objects"]] == [1002, 1003]
    assert client.get("/catalog/objects?page_size=501").status_code == 422


def test_catalog_summary_uses_real_record_classifications(monkeypatch) -> None:
    records = [
        normalize_satcat(satcat_record()),
        normalize_satcat(satcat_record(NORAD_CAT_ID="2", OBJECT_TYPE="R/B", OPS_STATUS_CODE="-")),
        normalize_satcat(satcat_record(NORAD_CAT_ID="3", OBJECT_TYPE="DEB", OPS_STATUS_CODE="?")),
    ]
    monkeypatch.setattr(main, "public_catalog", lambda: (records, "now", "cache", None))
    counts = main.catalog_summary()["counts"]
    assert counts["activePayloads"] == 1
    assert counts["rocketBodies"] == 1
    assert counts["debris"] == 1


def test_public_catalog_persistent_fallback(tmp_path, monkeypatch) -> None:
    cache_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", cache_file)
    expected = [normalize_satcat(satcat_record())]
    main.write_public_catalog_cache(expected, "2026-08-29T00:00:00+00:00")
    assert main.read_public_catalog_cache() == (expected, "2026-08-29T00:00:00+00:00")


def test_public_catalog_cache_rejects_non_dict_entries(tmp_path, monkeypatch) -> None:
    # A hand-seeded or corrupt cache with a non-dict entry must read as a
    # miss, not hand the catalog endpoints a record they can't index.
    cache_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", cache_file)
    cache_file.write_text(json.dumps({"objects": [{"noradId": 25544}, "not-a-record"], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is None


def test_large_catalog_serialization_benchmark() -> None:
    fixture = [normalize_satcat(satcat_record(NORAD_CAT_ID=str(index + 1), OBJECT_NAME=f"OBJECT {index}")) for index in range(35_000)]
    started = time.perf_counter()
    payload = json.dumps({"objects": fixture}, separators=(",", ":"))
    elapsed = time.perf_counter() - started
    assert len(fixture) == 35_000
    assert len(payload) < 30_000_000
    assert elapsed < 5


def test_catalog_classification() -> None:
    assert identify_operator("STARLINK-1234") == "SpaceX"
    assert identify_purpose("GPS BIIR-5") == "Navigation"
    assert orbit_class(15.5) == "LEO"
    assert orbit_class(2.0) == "MEO"
    assert orbit_class(1.0) == "GEO"


def test_identify_purpose_iss_needs_a_whole_word() -> None:
    # The substring check used to tag any name containing "ISS" as a
    # crewed station — "MISSION-1" and "DISMISS" included.
    assert identify_purpose("ISS (ZARYA)") == "Crewed station"
    assert identify_purpose("ISS DEB") == "Crewed station"
    assert identify_purpose("MISSION-1") == "Other"
    assert identify_purpose("DISMISS") == "Other"


def test_identify_purpose_gps_needs_a_whole_word() -> None:
    # Issue #108: the substring check tagged "GPSAT-1" as Navigation
    # ("GPS" inside "GPSAT"). Every pattern token must match as a whole
    # word now, like ISS already did — hyphenated and spaced spellings
    # still match, embedded ones don't.
    assert identify_purpose("GPSAT-1") == "Other"
    assert identify_purpose("GPS BIIR-5") == "Navigation"
    assert identify_purpose("GPS IIF-1") == "Navigation"
    assert identify_purpose("SES-1") == "Communications"
    assert identify_purpose("O3B FM1") == "Communications"
    assert identify_purpose("STARLINK-1234") == "Broadband"
    assert identify_purpose("GOES-16") == "Weather"
    assert identify_purpose("LANDSAT 8") == "Earth observation"
    assert identify_purpose("CSS (TIANHE)") == "Crewed station"
    assert identify_purpose("TIANHE") == "Crewed station"


def test_identify_operator_needs_a_whole_word() -> None:
    # Issue #113: the substring check tagged "DOVETAIL-1" as Planet
    # ("DOVE" inside "DOVETAIL") and "STARLINKED-1" as SpaceX.
    # Every pattern token must match as a whole word now, like
    # identify_purpose already does — hyphenated and spaced spellings
    # still match, embedded ones don't.
    assert identify_operator("DOVETAIL-1") == "Other"
    assert identify_operator("STARLINKED-1") == "Other"
    assert identify_operator("STARLINK-1234") == "SpaceX"
    assert identify_operator("FLOCK 4A-1") == "Planet"
    assert identify_operator("DOVE-2") == "Planet"
    assert identify_operator("SES-10") == "SES"
    assert identify_operator("O3B FM1") == "SES"
    assert identify_operator("GLOBALSTAR-1") == "Globalstar"
    assert identify_operator("GLOBAL-1") == "BlackSky"
    assert identify_operator("LEMUR-2") == "Spire"


def test_curated_metadata_has_trusted_media_provenance() -> None:
    iss = curated_metadata("ISS (ZARYA)")
    assert iss["description"].startswith("The International Space Station")
    assert iss["imageUrl"].startswith("https://commons.wikimedia.org/")
    assert iss["imageCredit"]
    assert iss["imageSourceUrl"].startswith("https://commons.wikimedia.org/")


def test_curated_metadata_matches_whole_words_only() -> None:
    # Issue #45: the substring check handed ISS metadata to any name
    # containing "ISS" — "DISMISS" and "MISSION-1" included. Tokens must
    # match as whole words, like identify_purpose already does.
    assert curated_metadata("DISMISS") == {}
    assert curated_metadata("MISSION-1") == {}
    assert curated_metadata("STARLINK-1007")["description"].startswith("Starlink satellites")
    assert curated_metadata("GOES-16")["description"].startswith("NOAA spacecraft")
    assert curated_metadata("LANDSAT 8")["description"].startswith("Landsat spacecraft")
    assert curated_metadata("SENTINEL-1A")["description"].startswith("Sentinel spacecraft")
    assert curated_metadata("NOAA 19")["description"].startswith("NOAA spacecraft")
    assert curated_metadata("GPS BIIR-5")["description"].startswith("GPS spacecraft")
    assert curated_metadata("HUBBLE SPACE TELESCOPE")["description"].startswith("The Hubble Space Telescope")


def test_unknown_spacecraft_is_not_enriched_with_guesses() -> None:
    assert curated_metadata("UNKNOWN PAYLOAD 42") == {}


def test_api_root_identifies_service() -> None:
    assert api_root() == {"service": "AstraScope API", "status": "online", "docs": "/docs"}


def test_health_check_identifies_service() -> None:
    assert health_check()["service"] == "astrascope-backend"


def test_main_uses_the_canonical_impact_module() -> None:
    # Issue #88: main.py used to try the top-level `app` package first,
    # so running pytest from backend/ loaded a second copy of the impact
    # module and the tests' monkeypatches missed it — the endpoints hit
    # live upstream data instead of the fakes. The canonical backend.app
    # copy must be the one main uses, and no second copy may load.
    import backend.app.api.impact as impact_api

    assert main.impact_router is impact_api.router
    assert "app.api.impact" not in sys.modules
    assert "app.core.config" not in sys.modules


def test_cors_origins_are_comma_separated() -> None:
    settings = Settings(cors_origins="https://orbiwatch.vercel.app, https://www.guillermobarreto.dev")
    assert settings.cors_origins_list() == [
        "https://orbiwatch.vercel.app",
        "https://www.guillermobarreto.dev",
    ]


def test_disk_cache_preserves_upstream_provenance(tmp_path, monkeypatch) -> None:
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)

    main.write_disk_cache([{"noradId": 25544, "objectType": "PAYLOAD"}], "2026-08-05T12:00:00+00:00", "celestrak")

    assert main.read_disk_cache() == (
        [{"noradId": 25544, "objectType": "PAYLOAD"}],
        "2026-08-05T12:00:00+00:00",
        "celestrak",
    )


def test_spacetrack_all_malformed_payload_raises_instead_of_caching_empty(monkeypatch, tmp_path) -> None:
    # Issue #65: an all-malformed payload passed the non-empty check, then
    # the per-record loop skipped every record, and the empty list was
    # still written to disk cache labeled "spacetrack". Like the CelesTrak
    # and SatNOGS paths, it must raise so fetch_primary_catalog falls
    # through to the next provider.
    class ConfiguredSpaceTrack:
        space_track_identity = "user"
        space_track_password = "pass"

        @staticmethod
        def has_space_track_credentials() -> bool:
            return True

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    class FakeOpener:
        def open(self, request, timeout=None):
            if request.full_url == main.SPACE_TRACK_LOGIN_URL:
                return FakeResponse(b"")
            return FakeResponse(json.dumps([None, "not-a-record", 42]).encode())

    class FullJar:
        # The login check only cares that the jar is non-empty; a real
        # cookie is beside the point for this test.
        def __bool__(self) -> bool:
            return True

    monkeypatch.setattr(main, "settings", ConfiguredSpaceTrack())
    monkeypatch.setattr(main, "CookieJar", FullJar)
    monkeypatch.setattr(main, "build_opener", lambda *args, **kwargs: FakeOpener())
    monkeypatch.setattr(main, "CACHE_FILE", tmp_path / "active-satellites.json")
    main.fetch_spacetrack_catalog.cache_clear()
    try:
        with pytest.raises(ValueError, match="no valid orbital records"):
            main.fetch_spacetrack_catalog(1)
    finally:
        main.fetch_spacetrack_catalog.cache_clear()
    assert not (tmp_path / "active-satellites.json").exists()


def test_primary_catalog_falls_back_to_celestrak(monkeypatch) -> None:
    class ConfiguredSpaceTrack:
        @staticmethod
        def has_space_track_credentials() -> bool:
            return True

    def fail_spacetrack(_cache_window: int):
        raise ValueError("authentication failed")

    monkeypatch.setattr(main, "settings", ConfiguredSpaceTrack())
    monkeypatch.setattr(main, "fetch_spacetrack_catalog", fail_spacetrack)
    monkeypatch.setattr(main, "fetch_catalog", lambda _cache_window: ([{"noradId": 25544}], "now"))

    assert main.fetch_primary_catalog(1) == ([{"noradId": 25544}], "now", "celestrak")


def test_provider_failure_retry_is_shorter_than_catalog_cache() -> None:
    assert main.FAILURE_RETRY_SECONDS < main.CACHE_SECONDS
    assert main.FAILURE_RETRY_SECONDS == 5 * 60


def test_bulk_celestrak_download_allows_slow_cold_start() -> None:
    assert main.CELESTRAK_TIMEOUT_SECONDS >= 120


def test_public_catalog_skips_malformed_rows_individually(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", tmp_path / "public-catalog.json")
    main.fetch_public_catalog.cache_clear()

    fieldnames = list(satcat_record().keys())
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerow(satcat_record())
    writer.writerow(satcat_record(OBJECT_NAME="BAD ROW", NORAD_CAT_ID="not-a-number"))
    writer.writerow(satcat_record(OBJECT_NAME="OBJECT 2", NORAD_CAT_ID="2"))

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    def fake_urlopen(request, timeout=None, context=None):
        assert request.full_url == main.CELESTRAK_SATCAT_URL
        # Include a BOM: real SATCAT downloads decode with utf-8-sig.
        return FakeResponse(("\ufeff" + buffer.getvalue()).encode("utf-8"))

    monkeypatch.setattr(main, "urlopen", fake_urlopen)
    objects, updated_at = main.fetch_public_catalog(1)

    assert [item["noradId"] for item in objects] == [25544, 2]
    assert updated_at


def test_public_catalog_skips_oversized_csv_row(tmp_path, monkeypatch) -> None:
    # A SATCAT field past csv's 128 KiB limit raises csv.Error while the
    # DictReader is being iterated — not a ValueError, so it escaped
    # public_catalog's except clause and 500ed every catalog endpoint
    # instead of skipping that one row like the other malformed rows.
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", tmp_path / "public-catalog.json")
    main.fetch_public_catalog.cache_clear()

    fieldnames = list(satcat_record().keys())
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerow(satcat_record())
    writer.writerow(satcat_record(OBJECT_NAME="x" * 200_000, NORAD_CAT_ID="99999"))
    writer.writerow(satcat_record(OBJECT_NAME="OBJECT 2", NORAD_CAT_ID="2"))

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    monkeypatch.setattr(
        main, "urlopen",
        lambda request, timeout=None, context=None: FakeResponse(buffer.getvalue().encode("utf-8")),
    )
    try:
        objects, updated_at = main.fetch_public_catalog(1)
    finally:
        main.fetch_public_catalog.cache_clear()

    assert [item["noradId"] for item in objects] == [25544, 2]
    assert updated_at


def test_fetch_catalog_rejects_non_list_payload(monkeypatch, tmp_path) -> None:
    # A non-list CelesTrak payload (e.g. an upstream error object) must raise
    # instead of serving an empty sync labeled "celestrak" with no error.
    monkeypatch.setattr(main, "CACHE_FILE", tmp_path / "active-satellites.json")
    main.fetch_catalog.cache_clear()

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    monkeypatch.setattr(main, "urlopen", lambda *args, **kwargs: FakeResponse(b'{"error": "upstream busy"}'))
    try:
        with pytest.raises(ValueError, match="invalid catalog"):
            main.fetch_catalog(1)
    finally:
        main.fetch_catalog.cache_clear()


def test_fetch_catalog_skips_records_without_norad_id(monkeypatch, tmp_path) -> None:
    # A GP record with a garbage NORAD_CAT_ID normalizes to noradId 0 and
    # used to be served under a colliding "slug-0" id; the SATCAT path
    # already drops those (noradId > 0), so the orbital path does the same.
    monkeypatch.setattr(main, "CACHE_FILE", tmp_path / "active-satellites.json")
    main.fetch_catalog.cache_clear()

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    good = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.5,
        "OBJECT_TYPE": "PAYLOAD",
    }
    bad = dict(good, OBJECT_NAME="MYSTERY", NORAD_CAT_ID="not-a-number")
    payload = json.dumps([good, bad]).encode()
    monkeypatch.setattr(main, "urlopen", lambda *args, **kwargs: FakeResponse(payload))
    monkeypatch.setattr(main, "write_disk_cache", lambda *args, **kwargs: None)
    try:
        satellites, _ = main.fetch_catalog(1)
        assert [s["noradId"] for s in satellites] == [25544]
    finally:
        main.fetch_catalog.cache_clear()


def test_catalog_object_detail_preserves_satcat_identity(monkeypatch) -> None:
    # A GP/orbital record carries no OPS_STATUS_CODE or OBJECT_TYPE columns,
    # so its normalize() defaults ("UNKNOWN" status, "PAYLOAD" type) must not
    # overwrite the SATCAT record's authoritative values in the detail view.
    satcat = normalize_satcat(satcat_record(
        OBJECT_NAME="COSMOS 2251 DEB",
        OBJECT_ID="1993-036BL",
        NORAD_CAT_ID="33777",
        OBJECT_TYPE="DEB",
        OPS_STATUS_CODE="D",
    ))
    orbit = normalize({
        "OBJECT_NAME": "COSMOS 2251 DEB",
        "OBJECT_ID": "1993-036BL",
        "NORAD_CAT_ID": 33777,
        "EPOCH": "2026-10-13T00:00:00Z",
        "MEAN_MOTION": 15.5,
        "INCLINATION": 74.0,
    }, "celestrak-gp")
    monkeypatch.setattr(main, "public_catalog", lambda: ([satcat], "now", "cache", None))
    monkeypatch.setattr(main, "read_disk_cache", lambda: ([orbit], "now", "celestrak"))

    body = main.catalog_object_detail(33777)["object"]

    assert body["id"] == "norad-33777"
    assert body["name"] == "COSMOS 2251 DEB"
    assert body["objectType"] == "DEBRIS"
    assert body["operationalStatus"] == "INACTIVE"
    assert body["launchDate"] == "1998-11-20"
    assert body["hasOrbitalData"] is True
    assert body["meanMotion"] == 15.5
    assert body["epoch"] == "2026-10-13T00:00:00Z"
    assert body["dataSources"] == {"catalog": "celestrak-satcat", "orbit": "celestrak-gp"}


def test_retry_gate_attempts_satnogs_fallback_without_cache(monkeypatch) -> None:
    # Issue #51: the 5-minute retry gate must not suppress the independent
    # SatNOGS fallback when no disk cache exists.
    monkeypatch.setattr(main, "read_disk_cache", lambda: None)
    monkeypatch.setattr(main, "last_failure_at", time.time())
    monkeypatch.setattr(main, "last_failure_error", "Orbital catalog providers are temporarily unavailable")
    monkeypatch.setattr(main, "fetch_satnogs_catalog", lambda _cache_window: ([{"noradId": 25544}], "now"))

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "satnogs"
    assert response["upstream"] == "satnogs"
    assert response["total"] == 1


def test_retry_gate_reports_unavailable_when_satnogs_also_fails(monkeypatch) -> None:
    monkeypatch.setattr(main, "read_disk_cache", lambda: None)
    monkeypatch.setattr(main, "last_failure_at", time.time())
    monkeypatch.setattr(main, "last_failure_error", "Orbital catalog providers are temporarily unavailable")

    def fail_satnogs(_cache_window: int):
        raise ValueError("SatNOGS down")

    monkeypatch.setattr(main, "fetch_satnogs_catalog", fail_satnogs)

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "unavailable"
    assert response["satellites"] == []
    assert response["total"] == 0


def test_fresh_satnogs_cache_served_as_cache_not_stale(monkeypatch) -> None:
    # A disk cache written minutes ago by the SatNOGS fallback is fresh
    # provider data: it must be served as "cache", not "stale-cache" with the
    # primary's failure error attached.
    from datetime import datetime, timezone
    fresh_stamp = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], fresh_stamp, "satnogs")
    )
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "cache"
    assert response["upstream"] == "satnogs"
    assert response["error"] is None
    assert response["total"] == 1


def test_retry_gate_prefers_live_satnogs_over_stale_cache(monkeypatch) -> None:
    # A stale disk cache must not shadow a working SatNOGS fallback: the
    # retry gate suppresses the primary upstream, not the independent
    # fallback (extends #51).
    from datetime import datetime, timedelta, timezone
    stale_stamp = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], stale_stamp, "celestrak")
    )
    monkeypatch.setattr(main, "last_failure_at", time.time())
    monkeypatch.setattr(main, "last_failure_error", "Orbital catalog providers are temporarily unavailable")
    monkeypatch.setattr(main, "fetch_satnogs_catalog", lambda _cache_window: ([{"noradId": 25544}], "now"))

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "satnogs"
    assert response["upstream"] == "satnogs"
    # Live fallback data must not be paired with the primary's stale error.
    assert response["error"] is None
    assert response["total"] == 1


def test_retry_gate_serves_stale_cache_when_satnogs_also_fails(monkeypatch) -> None:
    from datetime import datetime, timedelta, timezone
    stale_stamp = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], stale_stamp, "celestrak")
    )
    monkeypatch.setattr(main, "last_failure_at", time.time())
    monkeypatch.setattr(main, "last_failure_error", "Orbital catalog providers are temporarily unavailable")

    def fail_satnogs(_cache_window: int):
        raise ValueError("SatNOGS down")

    monkeypatch.setattr(main, "fetch_satnogs_catalog", fail_satnogs)

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "stale-cache"
    assert response["error"] == "Orbital catalog providers are temporarily unavailable"
    assert response["total"] == 1


def test_providers_reports_satnogs_last_success(monkeypatch) -> None:
    # Issue #54: when the disk cache was written by the SatNOGS fallback, the
    # providers endpoint must surface its lastSuccess instead of omitting it.
    stamp = "2026-10-23T12:00:00+00:00"
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], stamp, "satnogs")
    )
    monkeypatch.setattr(main, "read_public_catalog_cache", lambda: None)

    status = main.catalog_provider_status()

    assert status["satnogs"]["lastSuccess"] == stamp


def test_providers_satnogs_last_success_none_for_other_upstreams(monkeypatch) -> None:
    stamp = "2026-10-23T12:00:00+00:00"
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], stamp, "spacetrack")
    )
    monkeypatch.setattr(main, "read_public_catalog_cache", lambda: None)

    status = main.catalog_provider_status()

    assert status["satnogs"]["lastSuccess"] is None
    assert status["spaceTrack"]["lastSuccess"] == stamp


def test_providers_celestrak_last_success_compares_instants_not_strings(monkeypatch) -> None:
    # The two caches can carry the same instant spelled differently
    # (hand-seeded files, a -05:00 offset instead of +00:00). max() over
    # the raw strings picks "2026-11-15T19:30:00+00:00" here, but the
    # orbital stamp names 20:00 UTC — half an hour later.
    orbital_stamp = "2026-11-15T15:00:00-05:00"
    catalog_stamp = "2026-11-15T19:30:00+00:00"
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], orbital_stamp, "celestrak")
    )
    monkeypatch.setattr(
        main, "read_public_catalog_cache", lambda: ([{"noradId": 25544}], catalog_stamp)
    )

    status = main.catalog_provider_status()

    assert status["celestrak"]["lastSuccess"] == orbital_stamp


def test_providers_celestrak_last_success_z_suffix_vs_fractional_seconds(monkeypatch) -> None:
    # Same second, different spellings: "Z" sorts after "." so string max
    # picks the Z stamp, but the fractional-seconds stamp is half a second
    # later.
    orbital_stamp = "2026-11-15T20:00:00Z"
    catalog_stamp = "2026-11-15T20:00:00.500000+00:00"
    monkeypatch.setattr(
        main, "read_disk_cache", lambda: ([{"noradId": 25544}], orbital_stamp, "celestrak")
    )
    monkeypatch.setattr(
        main, "read_public_catalog_cache", lambda: ([{"noradId": 25544}], catalog_stamp)
    )

    status = main.catalog_provider_status()

    assert status["celestrak"]["lastSuccess"] == catalog_stamp


def test_catalog_orbits_does_not_trip_satellites_retry_gate(monkeypatch) -> None:
    # Issue #49: catalog_orbits fans out through list_satellites' fetch path,
    # so a failed upstream sync there must not arm the /satellites retry gate.
    monkeypatch.setattr(main, "read_disk_cache", lambda: None)
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    def fail_primary(_cache_window: int):
        raise URLError("primary down")

    def fail_satnogs(_cache_window: int):
        raise ValueError("SatNOGS down")

    monkeypatch.setattr(main, "fetch_primary_catalog", fail_primary)
    monkeypatch.setattr(main, "fetch_satnogs_catalog", fail_satnogs)
    monkeypatch.setattr(main, "public_catalog", lambda: ([], "now", "cache", None))

    body = main.catalog_orbits()

    assert body["objects"] == []
    assert main.last_failure_at == 0.0


def test_satellites_endpoint_still_trips_retry_gate(monkeypatch) -> None:
    # Control for the #49 fix: the public /satellites endpoint still records
    # its own failures in the retry gate.
    monkeypatch.setattr(main, "read_disk_cache", lambda: None)
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    def fail_primary(_cache_window: int):
        raise URLError("primary down")

    def fail_satnogs(_cache_window: int):
        raise ValueError("SatNOGS down")

    monkeypatch.setattr(main, "fetch_primary_catalog", fail_primary)
    monkeypatch.setattr(main, "fetch_satnogs_catalog", fail_satnogs)

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "unavailable"
    assert main.last_failure_at > 0.0


def test_tle_scientific_parses_implied_decimal_exponent() -> None:
    assert main._tle_scientific(" 12183-3") == pytest.approx(1.2183e-4)
    assert main._tle_scientific(" 00000-0") == 0.0
    assert main._tle_scientific("-11606-4") == pytest.approx(-1.1606e-5)
    assert main._tle_scientific("        ") == 0.0
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        main._tle_scientific("not-a-field")


def test_tle_scientific_rejects_short_drag_term_field() -> None:
    # A drag-term field is a mantissa plus a two-digit exponent, so it
    # needs at least three characters: a one- or two-character field
    # used to parse as 0.0 and silently report no drag for a malformed
    # slot. It is a malformed record instead. A three-character field
    # (one mantissa digit, two-digit exponent) still parses.
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        main._tle_scientific("12")
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        main._tle_scientific("5")
    assert main._tle_scientific("1-3") == pytest.approx(1e-4)


def test_normalize_satnogs_parses_tle_drag_terms() -> None:
    # SatNOGS TLE line 1 carries real drag terms; they must not be
    # hardcoded to 0 like before.
    satellite = normalize_satnogs(ISS)
    assert satellite["bstar"] == pytest.approx(1.2183e-4)
    assert satellite["meanMotionDot"] == pytest.approx(6.342e-5)
    assert satellite["meanMotionDdot"] == 0.0


def test_normalize_satnogs_rejects_non_finite_tle_floats() -> None:
    # A "nan"/"inf" in a fixed-width numeric slot parses fine with
    # float(), but it is not a measurement: serving it would break
    # strict JSON serialization of the feed (NaN is not JSON) and an
    # inf mean motion used to mislabel the record LEO. A non-finite
    # value is a malformed record, so it is rejected like any other
    # unparseable TLE field and the per-record skip drops it.
    tle2_nan_mean_motion = ISS["tle2"][:52] + "        nan" + ISS["tle2"][63:]
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        normalize_satnogs({**ISS, "tle2": tle2_nan_mean_motion})
    tle2_inf_inclination = ISS["tle2"][:8] + "     inf" + ISS["tle2"][16:]
    with pytest.raises(ValueError, match="Invalid SatNOGS TLE record"):
        normalize_satnogs({**ISS, "tle2": tle2_inf_inclination})
    # A finite value in the same slots still normalizes.
    assert normalize_satnogs(ISS)["meanMotion"] == pytest.approx(15.49313226578933)


def test_normalize_satnogs_reads_out_of_range_elements_as_no_data() -> None:
    # The GP path already reads out-of-range orbital elements as no
    # data; the SatNOGS fallback served them raw, so a bad TLE plotted
    # an inclination of 999.9999 or a negative mean motion straight
    # into the catalog. Same ranges as normalize(), same 0 fallback.
    # Boundary values are real orbits and stay.
    bad = {**ISS, "tle2": ISS["tle2"][:8] + "999.9999" + ISS["tle2"][16:]}
    bad = {**bad, "tle2": bad["tle2"][:17] + "400.0000" + bad["tle2"][25:]}
    bad = {**bad, "tle2": bad["tle2"][:34] + "361.0000" + bad["tle2"][42:]}
    bad = {**bad, "tle2": bad["tle2"][:43] + "999.9999" + bad["tle2"][51:]}
    bad = {**bad, "tle2": bad["tle2"][:52] + "-15.4931322" + bad["tle2"][63:]}
    satellite = normalize_satnogs(bad)
    assert satellite["inclination"] == 0
    assert satellite["raan"] == 0
    assert satellite["argPericenter"] == 0
    assert satellite["meanAnomaly"] == 0
    assert satellite["meanMotion"] == 0
    assert satellite["orbit"] == "OTHER"
    edge = {**ISS, "tle2": ISS["tle2"][:8] + "180.0000" + ISS["tle2"][16:]}
    edge = {**edge, "tle2": edge["tle2"][:17] + "360.0000" + edge["tle2"][25:]}
    satellite = normalize_satnogs(edge)
    assert satellite["inclination"] == 180
    assert satellite["raan"] == 360
    assert satellite["meanMotion"] == pytest.approx(15.49313226578933)


def test_gp_decay_date_must_be_a_real_date_string() -> None:
    # A decay date of the wrong type is absent, not a decay: a dict,
    # number, or list DECAY_DATE is truthy, so the GP normalizer used
    # to mark the record DECAYED even though no decay date was given —
    # and a whitespace-only string did the same. The SATCAT normalizer
    # already strips its decay date before calling operational_status,
    # so the two paths disagreed on the same input. Only a non-blank
    # string counts as a decay.
    base = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.5,
        "OPS_STATUS_CODE": "+",
    }
    for bad_decay in ({"date": "2020-01-01"}, 20200101, ["2020-01-01"], "   "):
        assert normalize({**base, "DECAY_DATE": bad_decay})["operationalStatus"] == "ACTIVE"
    assert operational_status("+", {"date": "2020-01-01"}) == "ACTIVE"
    assert operational_status("+", "   ") == "ACTIVE"
    # A real decay date still decays, and a missing one still does not.
    assert normalize({**base, "DECAY_DATE": "2020-01-01"})["operationalStatus"] == "DECAYED"
    assert normalize({**base, "DECAY_DATE": None})["operationalStatus"] == "ACTIVE"
    assert operational_status("+", "2020-01-01") == "DECAYED"


def test_gp_normalization_null_fields_use_fallbacks_not_none_string() -> None:
    # An explicit null used to bypass the missing-key defaults, so a
    # record with OBJECT_NAME null was literally named "None".
    item = normalize({
        "OBJECT_NAME": None,
        "OBJECT_ID": None,
        "NORAD_CAT_ID": 25544,
        "EPOCH": None,
        "COUNTRY_CODE": None,
        "MEAN_MOTION": 15.5,
        "OBJECT_TYPE": "PAYLOAD",
    })
    assert item["name"] == "Unknown satellite"
    assert item["objectId"] == "unknown"
    assert item["epoch"] == ""
    assert item["countryCode"] == "Unknown"
    assert item["orbitalDataUpdatedAt"] == ""
    assert "None" not in item["id"]


def test_gp_normalization_treats_non_string_fields_as_absent() -> None:
    # Same family as the null fallbacks above and issue #69: a dict
    # OBJECT_NAME used to be str()-coerced into a satellite literally
    # named "{'weird': 'dict'}", with a matching garbage slug id, and a
    # list OBJECT_ID became "['x']". Non-string values are absent, not
    # coerced, so the record keeps its fallbacks.
    item = normalize({
        "OBJECT_NAME": {"weird": "dict"},
        "OBJECT_ID": ["x"],
        "NORAD_CAT_ID": 25544,
        "EPOCH": {"epoch": "2026-01-01"},
        "COUNTRY_CODE": ["US"],
        "MEAN_MOTION": 15.5,
        "OBJECT_TYPE": "PAYLOAD",
    })
    assert item["name"] == "Unknown satellite"
    assert item["objectId"] == "unknown"
    assert item["epoch"] == ""
    assert item["countryCode"] == "Unknown"
    assert item["internationalDesignator"] is None
    assert item["orbitalDataUpdatedAt"] == ""
    assert item["id"] == "unknown-satellite-25544"


def test_gp_normalization_treats_whitespace_only_name_as_absent() -> None:
    # A whitespace-only OBJECT_NAME is truthy, so it used to be served as
    # the satellite name (with a "satellite-<norad>" slug id) instead of
    # falling back — the same shape the SatNOGS tle0 and NEO name fixes
    # already closed in their own normalizers.
    item = normalize({
        "OBJECT_NAME": "   ",
        "OBJECT_ID": "2026-001A",
        "NORAD_CAT_ID": 25544,
        "MEAN_MOTION": 15.5,
    })
    assert item["name"] == "Unknown satellite"
    assert item["id"] == "unknown-satellite-25544"
    # A padded-but-real name is stripped, not served with the padding.
    item = normalize({
        "OBJECT_NAME": "  ISS (ZARYA)  ",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544,
        "MEAN_MOTION": 15.5,
    })
    assert item["name"] == "ISS (ZARYA)"


def test_gp_normalization_treats_whitespace_only_string_fields_as_absent() -> None:
    # The name got the strip treatment, but the other GP string fields
    # didn't: a whitespace-only OBJECT_ID, EPOCH, or COUNTRY_CODE is
    # truthy, so it sailed past the falsy fallbacks and was served as
    # "   " (objectId, internationalDesignator, epoch, countryCode).
    item = normalize({
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "   ",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "   ",
        "COUNTRY_CODE": "   ",
        "MEAN_MOTION": 15.5,
    })
    assert item["objectId"] == "unknown"
    assert item["internationalDesignator"] is None
    assert item["epoch"] == ""
    assert item["orbitalDataUpdatedAt"] == ""
    assert item["countryCode"] == "Unknown"
    # Padded-but-real values are stripped, not served with the padding.
    item = normalize({
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "  1998-067A  ",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "  2026-08-01T00:00:00Z  ",
        "COUNTRY_CODE": "  US  ",
        "MEAN_MOTION": 15.5,
    })
    assert item["objectId"] == "1998-067A"
    assert item["internationalDesignator"] == "1998-067A"
    assert item["epoch"] == "2026-08-01T00:00:00Z"
    assert item["countryCode"] == "US"


def test_gp_normalization_unparseable_epoch_reads_as_absent() -> None:
    # Issue #136: the GP epoch was only stripped, so a garbage EPOCH
    # string was served as-is in epoch/orbitalDataUpdatedAt, where the
    # frontend renders it as an invalid date. SATCAT dates already go
    # through _satcat_date; an epoch that does not parse is absent the
    # same way, and a real one (Z, offset, or fractional) is untouched.
    for garbage in ("not-a-date", "2026-13-01T00:00:00Z", "2026-08-01T99:99:99"):
        item = normalize({
            "OBJECT_NAME": "ISS (ZARYA)",
            "NORAD_CAT_ID": 25544,
            "EPOCH": garbage,
            "MEAN_MOTION": 15.5,
        })
        assert item["epoch"] == ""
        assert item["orbitalDataUpdatedAt"] == ""
    for epoch in ("2026-08-01T00:00:00Z", "2026-08-01T00:00:00.123456",
                  "2026-08-01T00:00:00+00:00"):
        item = normalize({
            "OBJECT_NAME": "ISS (ZARYA)",
            "NORAD_CAT_ID": 25544,
            "EPOCH": epoch,
            "MEAN_MOTION": 15.5,
        })
        assert item["epoch"] == epoch
        assert item["orbitalDataUpdatedAt"] == epoch


def test_gp_epoch_bare_date_reads_as_absent() -> None:
    # A bare date parses as midnight, but an epoch carries a time of
    # day: "2026-08-01" (even with a Z) was served unchanged in
    # epoch/orbitalDataUpdatedAt, claiming a midnight epoch the
    # provider never sent. The fireball and NEO parsers already
    # reject date-only stamps as malformed; the GP epoch reads as
    # absent the same way, and a stamp with a time is untouched.
    for bare in ("2026-08-01", "2026-08-01Z", "2026-08-01z", "20260801"):
        item = normalize({
            "OBJECT_NAME": "ISS (ZARYA)",
            "NORAD_CAT_ID": 25544,
            "EPOCH": bare,
            "MEAN_MOTION": 15.5,
        })
        assert item["epoch"] == ""
        assert item["orbitalDataUpdatedAt"] == ""
    for epoch in ("2026-08-01T00:00:00Z", "2026-08-01 00:00:00"):
        item = normalize({
            "OBJECT_NAME": "ISS (ZARYA)",
            "NORAD_CAT_ID": 25544,
            "EPOCH": epoch,
            "MEAN_MOTION": 15.5,
        })
        assert item["epoch"] == epoch


def test_normalize_rejects_non_finite_and_garbage_floats() -> None:    # Issue #73: normalize() called float() directly, so "inf"/"nan"
    # sailed into the catalog (breaking JSON output and numeric filters)
    # and a garbage string raised ValueError and dropped the record.
    # All three now mean "no data" and fall back to 0.
    item = normalize({
        "OBJECT_NAME": "BAD FLOATS",
        "OBJECT_ID": "2026-001A",
        "NORAD_CAT_ID": 100001,
        "MEAN_MOTION": "inf",
        "INCLINATION": "nan",
        "ECCENTRICITY": "not-a-number",
        "BSTAR": "1e999",
    })
    assert item["meanMotion"] == 0
    assert item["inclination"] == 0
    assert item["eccentricity"] == 0
    assert item["bstar"] == 0
    assert item["orbit"] == "OTHER"


def test_normalize_reads_out_of_range_orbital_elements_as_no_data() -> None:
    # Inclination is an angle (0-180), eccentricity runs 0 to just under 1
    # for anything in Earth orbit, and mean motion cannot be negative: a
    # value outside those ranges is bad data, not a measurement. It reads
    # as 0, the GP path's "no data", the way garbage strings already do.
    # Boundary values are real orbits and stay.
    item = normalize({
        "OBJECT_NAME": "BAD ELEMENTS",
        "OBJECT_ID": "2026-001A",
        "NORAD_CAT_ID": 100001,
        "MEAN_MOTION": -15.5,
        "INCLINATION": -51.6,
        "ECCENTRICITY": 1.5,
    })
    assert item["meanMotion"] == 0
    assert item["inclination"] == 0
    assert item["eccentricity"] == 0
    assert item["orbit"] == "OTHER"
    item = normalize({
        "OBJECT_NAME": "EDGE ELEMENTS",
        "OBJECT_ID": "2026-001A",
        "NORAD_CAT_ID": 100001,
        "MEAN_MOTION": 15.5,
        "INCLINATION": 180,
        "ECCENTRICITY": 0.97,
    })
    assert item["meanMotion"] == 15.5
    assert item["inclination"] == 180
    assert item["eccentricity"] == 0.97
    assert item["orbit"] == "LEO"


def test_normalize_falls_back_to_zero_for_garbage_ids() -> None:
    # Issue #75: normalize() called int() directly, so a non-numeric
    # NORAD_CAT_ID raised ValueError and dropped the whole record. It
    # now means "no data" and falls back to 0, like the float fields.
    item = normalize({
        "OBJECT_NAME": "BAD ID",
        "OBJECT_ID": "2026-001A",
        "NORAD_CAT_ID": "ABC",
        "ELEMENT_SET_NO": "not-a-number",
        "MEAN_MOTION": 15.5,
    })
    assert item["noradId"] == 0
    assert item["elementSetNo"] == 0
    assert item["id"] == "bad-id-0"
    satcat = normalize_satcat(satcat_record(NORAD_CAT_ID="ABC"))
    assert satcat["noradId"] == 0


def test_disk_cache_rejects_non_string_upstream(tmp_path, monkeypatch) -> None:
    # Same class as the dataSources fix: the upstream label is checked
    # against a set, and a list or dict is unhashable, so a hand-seeded
    # cache with a non-string upstream raised TypeError in read_disk_cache
    # — which its except clause does not catch — and 500ed every endpoint
    # that reads the cache. It reads as a miss now, so the catalog
    # re-syncs instead of serving a 500. A plain string upstream still
    # reads fine.
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)
    record = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    for bad_upstream in (["spacetrack"], {"name": "spacetrack"}, 42):
        cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [record], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": bad_upstream}), encoding="utf-8")
        assert main.read_disk_cache() is None
    cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [record], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "spacetrack"}), encoding="utf-8")
    assert main.read_disk_cache() is not None


def test_public_catalog_cache_rejects_records_missing_keys(tmp_path, monkeypatch) -> None:
    # Issue #93: a hand-seeded cache record missing the keys the catalog
    # endpoints index (name, objectType, operationalStatus, decayDate)
    # used to 500 every catalog endpoint; it reads as a miss now.
    cache_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", cache_file)
    cache_file.write_text(json.dumps({"objects": [{"noradId": 25544, "name": "ISS"}], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is None


def test_public_catalog_cache_rejects_non_dict_data_sources(tmp_path, monkeypatch) -> None:
    # Same class as issue #93: a record with every indexed key but a
    # string dataSources passed validation, then catalog_object_detail
    # spread it ({**item["dataSources"]}) and 500ed. It reads as a miss
    # now, so public_catalog re-syncs instead of serving a 500.
    cache_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", cache_file)
    record = normalize_satcat(satcat_record())
    record["dataSources"] = "celestrak-satcat"
    cache_file.write_text(json.dumps({"objects": [record], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is None
    record["dataSources"] = {"catalog": "celestrak-satcat"}
    cache_file.write_text(json.dumps({"objects": [record], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is not None


def test_disk_cache_rejects_records_missing_keys(tmp_path, monkeypatch) -> None:
    # Same class as the public catalog: an orbital record without the
    # noradId/objectType the endpoints index must read as a miss.
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)
    cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [{"noradId": 25544}], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "celestrak"}), encoding="utf-8")
    assert main.read_disk_cache() is None


def test_disk_cache_rejects_non_dict_data_sources(tmp_path, monkeypatch) -> None:
    # Same class as the public-catalog #93 fix: an orbital record with
    # every indexed key but a string dataSources passed validation, then
    # catalog_object_detail spread it ({**...}) and 500ed. It reads as a
    # miss now, so the catalog re-syncs instead of serving a 500.
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)
    record = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    record["dataSources"] = "space-track"
    cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [record], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "spacetrack"}), encoding="utf-8")
    assert main.read_disk_cache() is None
    record["dataSources"] = {"orbit": "space-track"}
    cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [record], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "spacetrack"}), encoding="utf-8")
    assert main.read_disk_cache() is not None


def test_disk_cache_rejects_non_string_name_operator_orbit(tmp_path, monkeypatch) -> None:
    # Same class as the dataSources fix: a hand-seeded record with a
    # non-string name passed validation, then the /satellites search
    # filter called .casefold() on it and 500ed (the operator/orbit
    # filters call .lower()). It reads as a miss now, so the catalog
    # re-syncs instead of serving a 500. A record missing those fields
    # entirely is still fine — the filters default them to "".
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)
    record = normalize({
        "OBJECT_NAME": "SARAMAGO",
        "OBJECT_ID": "2026-999A",
        "NORAD_CAT_ID": 100123,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.1,
        "OBJECT_TYPE": "PAYLOAD",
    }, "space-track")
    for field in ("name", "operator", "orbit"):
        bad = dict(record)
        bad[field] = 123
        cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [bad], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "spacetrack"}), encoding="utf-8")
        assert main.read_disk_cache() is None
    sparse = dict(record)
    for field in ("name", "operator", "orbit"):
        sparse.pop(field, None)
    cache_file.write_text(json.dumps({"schemaVersion": main.CACHE_SCHEMA_VERSION, "satellites": [sparse], "updatedAt": "2026-08-05T12:00:00+00:00", "upstream": "spacetrack"}), encoding="utf-8")
    assert main.read_disk_cache() is not None


def test_numeric_parsers_reject_underscore_strings() -> None:
    # Issue #131: int()/float() accept Python-style digit grouping, so
    # "25_544" parsed as a real NORAD id and "1_5.5" as a real TLE
    # element. No upstream feed writes numbers that way; an underscore
    # string is garbage and reads as no data, like "ABC" already does.
    assert _gp_int("25_544") == 0
    assert _gp_int("25544_0.0") == 0
    assert main._gp_float("1_5") == 0
    with pytest.raises(ValueError):
        main._tle_int("25_544")
    with pytest.raises(ValueError):
        main._tle_float("1_5.5")
    with pytest.raises(ValueError):
        main._tle_scientific("1218_3-3")
    # Plain numbers still parse.
    assert _gp_int("25544") == 25544
    assert main._tle_int("25544") == 25544
    assert main._tle_float("15.5") == 15.5


def test_gp_garbage_decay_date_does_not_mark_decayed() -> None:
    # The SATCAT path validates DECAY_DATE through _satcat_date, but the
    # GP path passed the raw string to operational_status, so any
    # non-blank garbage ("not-a-date", "2020-13-45") marked the record
    # DECAYED. A decay date that does not parse is absent, the same way
    # a wrong-typed one already is.
    base = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.5,
        "OPS_STATUS_CODE": "+",
    }
    for bad_decay in ("not-a-date", "2020-13-45", "2020-02-30"):
        assert normalize({**base, "DECAY_DATE": bad_decay})["operationalStatus"] == "ACTIVE"
    assert normalize({**base, "DECAY_DATE": "2020-01-01"})["operationalStatus"] == "DECAYED"
    assert normalize({**base, "DECAY_DATE": "2020-01-01T12:00:00Z"})["operationalStatus"] == "DECAYED"


def test_public_catalog_cache_rejects_records_missing_orbit_class(tmp_path, monkeypatch) -> None:
    # Same class as issue #93: filter_catalog_objects indexes
    # item["orbitClass"] for the orbit filter, but the cache validator
    # never required it, so a hand-seeded record without one passed
    # validation and then KeyErrored that endpoint. It reads as a miss
    # now, so public_catalog re-syncs instead of serving a 500.
    cache_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", cache_file)
    record = normalize_satcat(satcat_record())
    del record["orbitClass"]
    cache_file.write_text(json.dumps({"objects": [record], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is None
    record["orbitClass"] = "LEO"
    cache_file.write_text(json.dumps({"objects": [record], "updatedAt": "2026-08-29T00:00:00+00:00"}), encoding="utf-8")
    assert main.read_public_catalog_cache() is not None


def test_future_dated_cache_is_not_fresh() -> None:
    # A hand-seeded (or clock-skewed) updatedAt in the future gave a
    # negative age, which is < CACHE_SECONDS, so the cache counted as
    # fresh until that future instant plus the TTL and no re-sync ever
    # ran. A future stamp is unusable, like an unparseable one: callers
    # fall through to a sync and only serve it as stale on failure.
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    assert main._cache_timestamp_age(future) is None
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    age = main._cache_timestamp_age(past)
    assert age is not None and age.total_seconds() > 0


def test_cache_write_failure_does_not_raise(tmp_path, monkeypatch) -> None:
    # The fetchers write the disk cache after a successful upstream
    # sync; a read-only/full disk raised OSError out of the write,
    # which fetch_primary_catalog/public_catalog read as a provider
    # failure and threw away the catalog they had just fetched. The
    # cache is an optimization: a failed write is logged, not fatal.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(main, "CACHE_FILE", blocker / "active-satellites.json")
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", blocker / "public-catalog.json")
    main.write_disk_cache([{"noradId": 25544}], "2026-08-05T12:00:00+00:00", "celestrak")
    main.write_public_catalog_cache([{"noradId": 25544}], "2026-08-05T12:00:00+00:00")


def test_empty_disk_cache_reads_as_a_miss(tmp_path, monkeypatch) -> None:
    # Issue #134: all() of an empty list is True, so a cache file with
    # satellites/objects [] and a fresh updatedAt was served as a fresh
    # catalog of total 0 instead of re-syncing. The fetchers raise on
    # zero records, so an empty cache is corrupt, not a real catalog.
    cache_file = tmp_path / "active-satellites.json"
    monkeypatch.setattr(main, "CACHE_FILE", cache_file)
    cache_file.write_text(json.dumps({
        "schemaVersion": main.CACHE_SCHEMA_VERSION,
        "satellites": [],
        "updatedAt": "2026-08-05T12:00:00+00:00",
        "upstream": "celestrak",
    }), encoding="utf-8")
    assert main.read_disk_cache() is None

    public_file = tmp_path / "public-catalog.json"
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", public_file)
    public_file.write_text(json.dumps({
        "objects": [],
        "updatedAt": "2026-08-05T12:00:00+00:00",
    }), encoding="utf-8")
    assert main.read_public_catalog_cache() is None


def test_satellites_operator_and_orbit_filters_strip_whitespace(monkeypatch) -> None:
    # operator/orbit were compared via .lower() with no strip, while
    # search in the same function strips: a pasted " SpaceX " or
    # " leo " matched nothing and silently emptied the feed, and so
    # did " all " and a blank " ". Padded values read as their
    # trimmed form, blank reads as no filter.
    from datetime import datetime, timezone
    fresh_stamp = datetime.now(timezone.utc).isoformat()
    record = normalize({
        "OBJECT_NAME": "STARLINK-1007",
        "OBJECT_ID": "2019-074A",
        "NORAD_CAT_ID": 44713,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.06,
        "OBJECT_TYPE": "PAYLOAD",
    })
    assert record["operator"] == "SpaceX"
    assert record["orbit"] == "LEO"
    monkeypatch.setattr(
        main, "read_disk_cache",
        lambda: ([record], fresh_stamp, "celestrak"),
    )
    monkeypatch.setattr(main, "last_failure_at", 0.0)

    assert main.list_satellites(operator=" SpaceX ", orbit=None, search=None)["total"] == 1
    assert main.list_satellites(operator=None, orbit=" leo ", search=None)["total"] == 1
    assert main.list_satellites(operator=" all ", orbit=" ALL ", search=None)["total"] == 1
    assert main.list_satellites(operator=" ", orbit="  ", search=None)["total"] == 1
    # A padded value that really does not match still filters.
    assert main.list_satellites(operator=" Planet ", orbit=None, search=None)["total"] == 0


def test_duplicate_norad_id_in_catalog_served_once(tmp_path, monkeypatch) -> None:
    # None of the catalog fetchers deduped on noradId, even though
    # records are keyed by it: the same object sent twice came back
    # twice under one id (and was written to the disk cache that
    # way), inflating every total while the detail lookup quietly
    # took the first copy. One record per noradId, first copy wins,
    # upstream order kept — the catalog twin of the fireball/NeoWs
    # duplicates. All four fetchers share the pattern, so all four
    # are checked here.
    monkeypatch.setattr(main, "CACHE_FILE", tmp_path / "active-satellites.json")
    monkeypatch.setattr(main, "PUBLIC_CATALOG_CACHE_FILE", tmp_path / "public-catalog.json")

    class FakeResponse:
        def __init__(self, body: bytes):
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

    gp_record = {
        "OBJECT_NAME": "ISS (ZARYA)",
        "OBJECT_ID": "1998-067A",
        "NORAD_CAT_ID": 25544,
        "EPOCH": "2026-08-01T00:00:00Z",
        "MEAN_MOTION": 15.5,
        "OBJECT_TYPE": "PAYLOAD",
    }
    gp_other = dict(gp_record, OBJECT_NAME="STARLINK-1007", OBJECT_ID="2019-074A", NORAD_CAT_ID=44713)

    fieldnames = list(satcat_record().keys())
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fieldnames)
    writer.writeheader()
    writer.writerow(satcat_record())
    writer.writerow(satcat_record())
    writer.writerow(satcat_record(OBJECT_NAME="OBJECT 2", NORAD_CAT_ID="2"))

    bodies = {
        main.CELESTRAK_SATCAT_URL: buffer.getvalue().encode("utf-8"),
        main.CELESTRAK_URL: json.dumps([gp_record, dict(gp_record), gp_other]).encode(),
        main.SATNOGS_URL: json.dumps([ISS, dict(ISS), {**ISS, "tle0": "OTHER", "norad_cat_id": 99999}]).encode(),
    }
    monkeypatch.setattr(
        main, "urlopen",
        lambda request, timeout=None, context=None: FakeResponse(bodies[request.full_url]),
    )

    main.fetch_public_catalog.cache_clear()
    main.fetch_catalog.cache_clear()
    main.fetch_satnogs_catalog.cache_clear()
    try:
        objects, _ = main.fetch_public_catalog(1)
        assert [item["noradId"] for item in objects] == [25544, 2]

        satellites, _ = main.fetch_catalog(1)
        assert [item["noradId"] for item in satellites] == [25544, 44713]
        # The deduped list is what lands in the disk cache, too.
        cached = main.read_disk_cache()
        assert [item["noradId"] for item in cached[0]] == [25544, 44713]

        satellites, _ = main.fetch_satnogs_catalog(1)
        assert [item["noradId"] for item in satellites] == [25544, 99999]
    finally:
        main.fetch_public_catalog.cache_clear()
        main.fetch_catalog.cache_clear()
        main.fetch_satnogs_catalog.cache_clear()

    class ConfiguredSpaceTrack:
        space_track_identity = "user"
        space_track_password = "secret"

        @staticmethod
        def has_space_track_credentials() -> bool:
            return True

    class FakeOpener:
        def open(self, request, timeout=None):
            if request.full_url == main.SPACE_TRACK_LOGIN_URL:
                return FakeResponse(b"")
            return FakeResponse(json.dumps([gp_record, dict(gp_record), gp_other]).encode())

    class FullJar:
        def __bool__(self) -> bool:
            return True

    monkeypatch.setattr(main, "settings", ConfiguredSpaceTrack())
    monkeypatch.setattr(main, "CookieJar", FullJar)
    monkeypatch.setattr(main, "build_opener", lambda *args, **kwargs: FakeOpener())
    main.fetch_spacetrack_catalog.cache_clear()
    try:
        satellites, _ = main.fetch_spacetrack_catalog(1)
        assert [item["noradId"] for item in satellites] == [25544, 44713]
    finally:
        main.fetch_spacetrack_catalog.cache_clear()


def test_normalize_satcat_pads_non_padded_dates_to_iso() -> None:
    # strptime accepts a non-padded "1998-11-2", and _satcat_date
    # returned the raw text, so launchDate/decayDate were served
    # non-ISO while the datetime form of the same date was
    # normalized to YYYY-MM-DD. The NEO approach date is already
    # normalized for the feed sort; serve the parsed date here too.
    item = normalize_satcat(satcat_record(LAUNCH_DATE="1998-11-2", DECAY_DATE="2020-1-1"))
    assert item["launchDate"] == "1998-11-02"
    assert item["decayDate"] == "2020-01-01"
    assert item["operationalStatus"] == "DECAYED"
    # A canonical date is served unchanged.
    item = normalize_satcat(satcat_record())
    assert item["launchDate"] == "1998-11-20"


def test_zero_age_disk_cache_is_fresh_not_a_miss(monkeypatch) -> None:
    # The freshness check read `if cached and cache_age and ...`,
    # and timedelta(0) is falsy: a cache stamped exactly now — the
    # freshest it can be — fell through to a primary re-sync
    # instead of being served. public_catalog already checks
    # `age is not None`; the orbital path now does the same.
    from datetime import timedelta
    stamp = "2026-08-01T00:00:00+00:00"
    record = {"noradId": 25544, "name": "ISS (ZARYA)", "operator": "NASA", "orbit": "LEO", "objectType": "PAYLOAD"}
    monkeypatch.setattr(main, "read_disk_cache", lambda: ([record], stamp, "celestrak"))
    monkeypatch.setattr(main, "_cache_timestamp_age", lambda updated_at: timedelta(0))
    monkeypatch.setattr(main, "last_failure_at", 0.0)
    primary_calls = []

    def fake_primary(cache_window):
        primary_calls.append(cache_window)
        return ([dict(record, noradId=99999)], stamp, "celestrak")

    monkeypatch.setattr(main, "fetch_primary_catalog", fake_primary)

    response = main.list_satellites(operator=None, orbit=None, search=None)

    assert response["source"] == "cache"
    assert [item["noradId"] for item in response["satellites"]] == [25544]
    assert primary_calls == []


def test_normalize_satcat_decay_before_launch_reads_as_no_dates() -> None:
    # Launch and decay were validated one at a time, never against
    # each other: a decay a year before the launch served both dates
    # and marked the record DECAYED. The pair contradicts itself, so
    # neither date can be trusted and both read as no data — the same
    # call as an apogee below the perigee. Status then comes from
    # the ops code alone. A same-day decay is still a real pair.
    item = normalize_satcat(satcat_record(
        LAUNCH_DATE="2020-01-01", DECAY_DATE="2019-01-01"))
    assert item["launchDate"] is None
    assert item["decayDate"] is None
    assert item["operationalStatus"] == "ACTIVE"
    assert item["isActive"] is True
    item = normalize_satcat(satcat_record(
        LAUNCH_DATE="2020-01-01", DECAY_DATE="2020-01-01"))
    assert item["launchDate"] == "2020-01-01"
    assert item["decayDate"] == "2020-01-01"
    assert item["operationalStatus"] == "DECAYED"


def test_failed_satcat_sync_is_not_retried_on_every_request(monkeypatch) -> None:
    # The orbital path arms a 5-minute retry gate after a primary
    # failure, but the public catalog had none: with a stale SATCAT
    # cache and the sync failing, every request paid a fresh failed
    # download before serving the stale copy. A failed sync now
    # arms the same gate; the stale copy and the error still serve,
    # and the sync runs again once the gate expires.
    stale = ([{"noradId": 25544}], "2020-01-01T00:00:00+00:00")
    monkeypatch.setattr(main, "read_public_catalog_cache", lambda: stale)
    monkeypatch.setattr(main, "satcat_last_failure_at", 0.0, raising=False)
    monkeypatch.setattr(main, "satcat_last_failure_error", None, raising=False)
    calls = []

    def fail_sync(_cache_window: int):
        calls.append(_cache_window)
        raise ValueError("sync down")

    monkeypatch.setattr(main, "fetch_public_catalog", fail_sync)

    first = main.public_catalog()
    second = main.public_catalog()

    assert len(calls) == 1
    assert first[2] == "stale-cache"
    assert second == first

    # Once the gate expires the sync is tried again, and a success
    # clears the gate instead of leaving it armed.
    monkeypatch.setattr(
        main, "satcat_last_failure_at",
        time.time() - main.FAILURE_RETRY_SECONDS - 1,
    )
    monkeypatch.setattr(
        main, "fetch_public_catalog",
        lambda _cache_window: ([{"noradId": 2}], "2026-01-01T00:00:00+00:00"),
    )
    objects, _updated_at, source, error = main.public_catalog()
    assert source == "celestrak-satcat"
    assert error is None
    assert [item["noradId"] for item in objects] == [2]
    assert main.satcat_last_failure_at == 0.0


def test_cors_origins_drop_trailing_slash_and_duplicates() -> None:
    # A browser Origin header never carries a trailing slash, so a
    # configured "https://example.com/" matched nothing and that
    # origin silently failed CORS. The slash is config punctuation,
    # not part of the origin: strip it, and a repeat of an origin
    # already listed (with or without the slash) lists once.
    settings = Settings(cors_origins=(
        "https://example.com/, https://example.com, "
        "https://www.guillermobarreto.dev/, http://localhost:5173, /"
    ))
    assert settings.cors_origins_list() == [
        "https://example.com",
        "https://www.guillermobarreto.dev",
        "http://localhost:5173",
    ]
