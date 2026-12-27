"""Tests for neo_service: normalize_neo edge cases and cache key hygiene."""

import pytest

from backend.app.services import neo_service
from backend.app.services.neo_service import normalize_neo


def _payload(**overrides):
    base = {
        "id": "3542519",
        "name": "(2010 PK9)",
        "is_potentially_hazardous_asteroid": False,
        "estimated_diameter": {
            "kilometers": {"estimated_diameter_min": 0.1, "estimated_diameter_max": 0.2}
        },
        "close_approach_data": [{
            "close_approach_date": "2026-08-08",
            "close_approach_date_full": "2026-Aug-08 12:00",
            "relative_velocity": {"kilometers_per_second": "12.5"},
            "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
            "orbiting_body": "Earth",
        }],
    }
    base.update(overrides)
    return base


def test_normalize_neo_rejects_missing_approach_date() -> None:
    payload = _payload()
    del payload["close_approach_data"][0]["close_approach_date"]
    assert normalize_neo(payload) is None


def test_normalize_neo_tolerates_null_nested_objects() -> None:
    payload = _payload()
    payload["estimated_diameter"] = None
    approach = payload["close_approach_data"][0]
    approach["relative_velocity"] = None
    approach["miss_distance"] = None
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm is None
    assert item.relativeVelocityKmS is None
    assert item.missDistanceKm is None


def test_normalize_neo_id_falls_back_to_reference_id() -> None:
    payload = _payload()
    del payload["id"]
    payload["neo_reference_id"] = "ref-123"
    item = normalize_neo(payload)
    assert item is not None
    assert item.id == "ref-123"


def test_normalize_neo_rejects_non_list_approaches() -> None:
    payload = _payload(close_approach_data="not-a-list")
    assert normalize_neo(payload) is None


def test_normalize_neo_hazard_flag_needs_a_real_boolean() -> None:
    # bool("false") is True, so a string-valued flag from upstream used to
    # mark an asteroid hazardous. Only a real JSON true counts.
    item = normalize_neo(_payload(is_potentially_hazardous_asteroid="false"))
    assert item is not None
    assert item.potentiallyHazardous is False
    item = normalize_neo(_payload(is_potentially_hazardous_asteroid=True))
    assert item is not None
    assert item.potentiallyHazardous is True


def test_key_fingerprint_is_stable_and_hides_the_key() -> None:
    fingerprint = neo_service._key_fingerprint("secret-key")
    assert fingerprint == neo_service._key_fingerprint("secret-key")
    assert "secret-key" not in fingerprint
    assert len(fingerprint) == 64


def test_fetch_neos_detects_key_rotation(monkeypatch) -> None:
    import backend.app.core.config as config_module

    class FakeSettings:
        nasa_api_key = "rotated-key"

    monkeypatch.setattr(config_module, "settings", FakeSettings())
    neo_service._fetch_neos_cached.cache_clear()
    try:
        with pytest.raises(ValueError, match="API key changed"):
            neo_service._fetch_neos_cached(7, neo_service._key_fingerprint("original-key"), 1)
    finally:
        neo_service._fetch_neos_cached.cache_clear()


def test_fetch_neos_rejects_non_dict_payload(monkeypatch) -> None:
    # A non-object NeoWs payload must surface as the structured upstream
    # error, not escape as an AttributeError 500: payload.get() on a list
    # is not one of the exceptions impact.py catches.
    import backend.app.core.config as config_module
    import json

    class FakeSettings:
        nasa_api_key = "test-key"

    class FakeResponse:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(config_module, "settings", FakeSettings())
    monkeypatch.setattr(
        neo_service,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps(["not", "a", "dict"]).encode()),
    )
    neo_service._fetch_neos_cached.cache_clear()
    try:
        with pytest.raises(ValueError, match="malformed data"):
            neo_service._fetch_neos_cached(7, neo_service._key_fingerprint("test-key"), 1)
    finally:
        neo_service._fetch_neos_cached.cache_clear()


def test_normalize_neo_tolerates_non_dict_nested_objects() -> None:
    # A non-dict truthy value (stray scalar) in a nested object must be
    # treated like null: skipped, not an AttributeError escaping as an
    # unhandled 500 for the whole feed.
    payload = _payload()
    payload["estimated_diameter"] = "n/a"
    approach = payload["close_approach_data"][0]
    approach["relative_velocity"] = "n/a"
    approach["miss_distance"] = ["not", "a", "dict"]
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm is None
    assert item.relativeVelocityKmS is None
    assert item.missDistanceKm is None


def test_normalize_neo_coerces_non_string_fields_to_none() -> None:
    # Non-string values in string fields must not escape as ValidationError
    # and drop the whole feed: they are treated as absent and the record
    # survives.
    payload = _payload()
    payload["nasa_jpl_url"] = ["not", "a", "url"]
    approach = payload["close_approach_data"][0]
    approach["orbiting_body"] = {"body": "Earth"}
    approach["close_approach_date_full"] = 20260808
    item = normalize_neo(payload)
    assert item is not None
    assert item.nasaJplUrl is None
    assert item.orbitingBody is None
    assert item.closeApproachDateTime is None


def test_optional_str_keeps_strings_and_drops_other_types() -> None:
    from backend.app.core.parsing import optional_str
    assert optional_str("Earth") == "Earth"
    assert optional_str(None) is None
    assert optional_str(123) is None
    assert optional_str(["x"]) is None


def test_optional_float_rejects_booleans() -> None:
    # float(True) is 1.0, so without an explicit guard a JSON true in a
    # numeric upstream field would silently parse as 1.0 instead of being
    # treated as malformed input.
    from backend.app.core.parsing import optional_float
    assert optional_float(True) is None
    assert optional_float(False) is None
    assert optional_float("2.5") == 2.5
    assert optional_float(0) == 0.0
    assert optional_float(None) is None
    assert optional_float("") is None
    assert optional_float("nan") is None
    assert optional_float(float("inf")) is None
    # A huge int raises OverflowError on float(), not ValueError: an
    # upstream field holding one used to fail the whole record instead
    # of reading as "no data".
    assert optional_float(10 ** 400) is None


def test_optional_float_rejects_underscores() -> None:
    # float("1_0") is 10.0 in Python, so an underscore in a numeric
    # upstream field used to parse as a measurement instead of malformed
    # input. Underscores read as no data, the way garbage strings
    # already do; plain numbers, decimals, and padded numbers still
    # parse, and a real int still passes through untouched.
    from backend.app.core.parsing import optional_float
    assert optional_float("1_0") is None
    assert optional_float("1_000") is None
    assert optional_float("_10") is None
    assert optional_float("1_0.5") is None
    assert optional_float("10") == 10.0
    assert optional_float("1.5") == 1.5
    assert optional_float(" 3 ") == 3.0
    assert optional_float(10) == 10.0


def test_normalize_neo_treats_non_string_id_and_name_as_absent() -> None:
    # Issue #69, continued: a dict id / list name used to be str()-coerced
    # into garbage ("{...}") instead of treated as absent, so the fallback
    # chain never ran. Non-string ids fall back to the reference id; a
    # non-string name falls back to "Unnamed object". With no usable id
    # and no usable name there is nothing to key the record on (issue
    # #104), so it is skipped instead of served under a date id.
    payload = _payload(id={"not": "an id"}, neo_reference_id=12345, name=["weird"])
    assert normalize_neo(payload) is None
    payload = _payload(id=["nope"], neo_reference_id="ref-9", name="(2010 PK9)")
    item = normalize_neo(payload)
    assert item is not None
    assert item.id == "ref-9"


def test_normalize_neo_id_falls_back_to_name_and_date() -> None:
    # Issue #104: an id-less object with a name keeps a stable, unique
    # id built from the name and its approach date, instead of the bare
    # date every id-less object on that date used to share.
    payload = _payload()
    del payload["id"]
    item = normalize_neo(payload)
    assert item is not None
    assert item.id == "(2010 PK9)-2026-08-08"


def test_normalize_neo_skips_id_less_unnamed_objects() -> None:
    # Issue #104: two id-less, unnamed objects approaching on the same
    # date used to collide on the bare approach date as their id. With
    # neither an id nor a name there is nothing to key on, so the
    # record is skipped.
    payload = _payload()
    del payload["id"]
    del payload["name"]
    assert normalize_neo(payload) is None


def test_normalize_neo_uses_earliest_approach_not_first() -> None:
    # Approaches are not guaranteed to arrive in date order, so the first
    # entry is not necessarily the next close approach.
    payload = _payload(close_approach_data=[
        {"close_approach_date": "2026-09-10",
         "close_approach_date_full": "2026-Sep-10 12:00",
         "relative_velocity": {"kilometers_per_second": "9"},
         "miss_distance": {"kilometers": "100", "lunar": "0.3"},
         "orbiting_body": "Earth"},
        {"close_approach_date": "2026-08-08",
         "close_approach_date_full": "2026-Aug-08 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"
    assert item.closeApproachDateTime == "2026-Aug-08 12:00"
    assert item.relativeVelocityKmS == 12.5


def test_normalize_neo_skips_undated_approaches() -> None:
    payload = _payload(close_approach_data=[
        {"relative_velocity": {"kilometers_per_second": "9"},
         "miss_distance": {"kilometers": "100", "lunar": "0.3"},
         "orbiting_body": "Earth"},
        {"close_approach_date": "2026-08-08",
         "close_approach_date_full": "2026-Aug-08 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"

def test_normalize_neo_parses_dates_not_strings() -> None:
    # String order would pick "2026-10-01" over "2026-9-2" ("1" < "9");
    # parsed-date order picks the September approach.
    payload = _payload(close_approach_data=[
        {"close_approach_date": "2026-10-01",
         "close_approach_date_full": "2026-Oct-01 12:00",
         "relative_velocity": {"kilometers_per_second": "9"},
         "miss_distance": {"kilometers": "100", "lunar": "0.3"},
         "orbiting_body": "Earth"},
        {"close_approach_date": "2026-9-2",
         "close_approach_date_full": "2026-Sep-02 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-09-02"


def test_normalize_neo_accepts_iso_datetime_approach_date() -> None:
    # The approach date used to parse with %Y-%m-%d only, so an ISO
    # datetime ("2026-08-08T12:00:00") dropped the approach — and the
    # object with it when it was the only one — even though the date
    # part is unambiguous. The date part is taken and the record
    # survives; a space-separated datetime and one with an offset
    # behave the same, and garbage still drops the approach.
    payload = _payload(close_approach_data=[
        {"close_approach_date": "2026-08-08T12:00:00",
         "close_approach_date_full": "2026-Aug-08 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"
    payload["close_approach_data"][0]["close_approach_date"] = "2026-08-08 12:00:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"
    payload["close_approach_data"][0]["close_approach_date"] = "2026-08-08T12:00:00+00:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"
    payload["close_approach_data"][0]["close_approach_date"] = "not-a-date"
    item = normalize_neo(payload)
    assert item is None


def test_normalize_neo_skips_unparseable_dates() -> None:
    payload = _payload(close_approach_data=[
        {"close_approach_date": "not-a-date",
         "relative_velocity": {"kilometers_per_second": "9"},
         "miss_distance": {"kilometers": "100", "lunar": "0.3"},
         "orbiting_body": "Earth"},
        {"close_approach_date": "2026-08-08",
         "close_approach_date_full": "2026-Aug-08 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-08-08"


def test_normalize_neo_tolerates_whitespace_padded_approach_date() -> None:
    # strptime rejects surrounding whitespace, so a padded date used to
    # drop the whole approach — and the object with it when it was the
    # only one. The date is stripped before parsing and normalized to
    # zero-padded ISO, like every other approach date.
    payload = _payload(close_approach_data=[
        {"close_approach_date": " 2026-09-02 ",
         "close_approach_date_full": "2026-Sep-02 12:00",
         "relative_velocity": {"kilometers_per_second": "12.5"},
         "miss_distance": {"kilometers": "384400", "lunar": "1.0"},
         "orbiting_body": "Earth"},
    ])
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDate == "2026-09-02"


def test_normalize_neo_treats_whitespace_only_id_and_name_as_absent() -> None:
    # A whitespace-only id is absent, not an id: "   " was truthy, so it
    # became the dedup key and blocked the neo_reference_id fallback,
    # and a whitespace-only name was served instead of "Unnamed object".
    payload = _payload(id="   ", name="   ", neo_reference_id="ref-123")
    item = normalize_neo(payload)
    assert item is not None
    assert item.id == "ref-123"
    assert item.name == "Unnamed object"
    # A padded-but-real id is stripped, not served with the padding.
    item = normalize_neo(_payload(id="  3542519  "))
    assert item is not None
    assert item.id == "3542519"


def test_normalize_neo_treats_whitespace_only_display_strings_as_absent() -> None:
    # The id, name, and approach date in this function already strip,
    # but the remaining display strings go through optional_str, which
    # returns a whitespace-only string as-is — so "   " was served as
    # the approach datetime, orbiting body, and JPL url.
    payload = _payload(nasa_jpl_url="   ")
    approach = payload["close_approach_data"][0]
    approach["close_approach_date_full"] = "   "
    approach["orbiting_body"] = "   "
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime is None
    assert item.orbitingBody is None
    assert item.nasaJplUrl is None
    # Padded-but-real values are stripped, not served with the padding.
    payload = _payload(nasa_jpl_url="  https://example.invalid/x  ")
    approach = payload["close_approach_data"][0]
    approach["close_approach_date_full"] = "  2026-Aug-08 12:00  "
    approach["orbiting_body"] = "  Earth  "
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime == "2026-Aug-08 12:00"
    assert item.orbitingBody == "Earth"
    assert item.nasaJplUrl == "https://example.invalid/x"


def test_normalize_neo_reads_unparseable_approach_datetime_as_no_data() -> None:
    # The approach date is parsed and rejected when unparseable, but
    # close_approach_date_full was only stripped, so a garbage stamp
    # was served raw and the frontend rendered it as an invalid date.
    # It now reads as no data; the record survives. Real NeoWs stamps
    # ("2026-Aug-08 12:00") and ISO stamps still pass through unchanged.
    payload = _payload()
    payload["close_approach_data"][0]["close_approach_date_full"] = "not-a-date at all"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime is None
    item = normalize_neo(_payload())
    assert item is not None
    assert item.closeApproachDateTime == "2026-Aug-08 12:00"
    payload = _payload()
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-08-08 12:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08 12:00"
    payload = _payload()
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-Aug-32 12:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime is None


def test_normalize_neo_keeps_iso_approach_datetime() -> None:
    # The display stamp accepted the NeoWs shapes and space-separated
    # ISO stamps, but an ISO datetime ("2026-08-08T12:00:00") read as
    # no data — even though the approach date now takes the date part
    # of one. It is kept and served unchanged; a Z or an offset rides
    # along, and garbage still reads as no data.
    payload = _payload()
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-08-08T12:00:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T12:00:00"
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-08-08T12:00:00Z"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T12:00:00Z"
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-08-08T12:00:00+00:00"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T12:00:00+00:00"
    # A bare date has no time to display, so it stays absent.
    payload["close_approach_data"][0]["close_approach_date_full"] = "2026-08-08"
    item = normalize_neo(payload)
    assert item is not None
    assert item.closeApproachDateTime is None


def test_normalize_neo_treats_negative_magnitudes_as_no_data() -> None:
    # Diameters, speed, and miss distances are magnitudes: a negative
    # value from upstream is bad data, not a measurement. It reads as no
    # data, the way out-of-range fireball coordinates already do — the
    # record survives, just without that one number. Zero is not negative
    # and still parses.
    payload = _payload()
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_min"] = -0.1
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_max"] = -0.2
    approach = payload["close_approach_data"][0]
    approach["relative_velocity"]["kilometers_per_second"] = "-12.5"
    approach["miss_distance"]["kilometers"] = "-384400"
    approach["miss_distance"]["lunar"] = "-1.0"
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm is None
    assert item.relativeVelocityKmS is None
    assert item.missDistanceKm is None
    assert item.missDistanceLunar is None
    # A negative minimum alone leaves the maximum intact, and zero stays.
    payload = _payload()
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_min"] = -0.1
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_max"] = 0
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm == 0


def test_normalize_neo_reads_inverted_diameter_range_as_no_data() -> None:
    # A minimum above the maximum is not a range: the two ends
    # contradict each other, so neither can be trusted and both read
    # as no data. The record survives, just without a size. An equal
    # pair is still a measurement.
    payload = _payload()
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_min"] = 0.5
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_max"] = 0.2
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm is None
    # A normal range and an equal pair are untouched.
    item = normalize_neo(_payload())
    assert item is not None
    assert item.estimatedDiameterMinKm == 0.1
    assert item.estimatedDiameterMaxKm == 0.2
    payload = _payload()
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_min"] = 0.2
    payload["estimated_diameter"]["kilometers"]["estimated_diameter_max"] = 0.2
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm == 0.2
    assert item.estimatedDiameterMaxKm == 0.2


def test_optional_non_negative_float() -> None:
    from backend.app.core.parsing import optional_non_negative_float
    assert optional_non_negative_float(-1) is None
    assert optional_non_negative_float("-2.5") is None
    assert optional_non_negative_float(0) == 0.0
    assert optional_non_negative_float("2.5") == 2.5
    assert optional_non_negative_float(None) is None
    assert optional_non_negative_float("nan") is None
    assert optional_non_negative_float(True) is None


def test_fetch_neos_caps_days_at_nasa_seven_day_max(monkeypatch) -> None:
    # Issue #101: NASA's feed endpoint rejects windows over 7 days, so
    # the service clamps the window instead of asking for a range
    # upstream will answer with a 400.
    import backend.app.core.config as config_module
    import json
    from datetime import date
    from urllib.parse import parse_qs, urlparse

    class FakeSettings:
        nasa_api_key = "test-key"

    class FakeResponse:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen = {}

    def fake_urlopen(request, *args, **kwargs):
        seen["url"] = request.full_url
        return FakeResponse(json.dumps({"near_earth_objects": {}}).encode())

    monkeypatch.setattr(config_module, "settings", FakeSettings())
    monkeypatch.setattr(neo_service, "urlopen", fake_urlopen)
    neo_service._fetch_neos_cached.cache_clear()
    try:
        assert neo_service.fetch_neos(30, "test-key", 1) == []
    finally:
        neo_service._fetch_neos_cached.cache_clear()
    query = parse_qs(urlparse(seen["url"]).query)
    start = date.fromisoformat(query["start_date"][0])
    end = date.fromisoformat(query["end_date"][0])
    assert (end - start).days == 6


def test_normalize_neo_same_day_approaches_pick_earliest_time() -> None:
    # Approaches were ordered by date only, so two approaches on the
    # same day kept upstream order: an 18:00 approach listed before a
    # 06:00 one was served as the next close approach, with its
    # velocity/miss distance, even though the earlier pass comes
    # first. The full timestamp breaks the same-day tie.
    entry = {
        "id": "1", "name": "X",
        "estimated_diameter": {"kilometers": {}},
        "close_approach_data": [
            {"close_approach_date": "2026-08-08", "close_approach_date_full": "2026-Aug-08 18:00",
             "relative_velocity": {"kilometers_per_second": "20"}, "miss_distance": {"kilometers": "200"},
             "orbiting_body": "Earth"},
            {"close_approach_date": "2026-08-08", "close_approach_date_full": "2026-Aug-08 06:00",
             "relative_velocity": {"kilometers_per_second": "10"}, "miss_distance": {"kilometers": "100"},
             "orbiting_body": "Earth"},
        ],
    }
    item = normalize_neo(entry)
    assert item is not None
    assert item.closeApproachDateTime == "2026-Aug-08 06:00"
    assert item.relativeVelocityKmS == 10
    assert item.missDistanceKm == 100


def test_normalize_neo_same_day_approaches_order_by_utc_not_wall_clock() -> None:
    # The same-day tiebreak compared wall-clock times and dropped UTC
    # offsets, so 06:00+05:00 (01:00Z) sorted after 03:00Z and the
    # later pass was served as the next approach. Offset stamps have
    # to be compared as the UTC instant they name; a naive stamp is
    # already UTC, the way NeoWs normally sends it.
    entry = {
        "id": "1", "name": "X",
        "estimated_diameter": {"kilometers": {}},
        "close_approach_data": [
            {"close_approach_date": "2026-08-08", "close_approach_date_full": "2026-08-08T03:00:00Z",
             "relative_velocity": {"kilometers_per_second": "10"}, "miss_distance": {"kilometers": "100"},
             "orbiting_body": "Earth"},
            {"close_approach_date": "2026-08-08", "close_approach_date_full": "2026-08-08T06:00:00+05:00",
             "relative_velocity": {"kilometers_per_second": "20"}, "miss_distance": {"kilometers": "200"},
             "orbiting_body": "Earth"},
        ],
    }
    item = normalize_neo(entry)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T06:00:00+05:00"
    assert item.relativeVelocityKmS == 20
    # The other direction: 01:00-05:00 is 06:00Z, after 03:00Z, even
    # though its wall clock reads earlier.
    entry["close_approach_data"][1]["close_approach_date_full"] = "2026-08-08T01:00:00-05:00"
    item = normalize_neo(entry)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T03:00:00Z"
    assert item.relativeVelocityKmS == 10
    # An offset can push the instant into the previous UTC day:
    # 01:00+05:00 on the 8th is 20:00Z on the 7th, still before
    # 03:00Z on the 8th, so the full instant decides, not the
    # converted time of day alone.
    entry["close_approach_data"][1]["close_approach_date_full"] = "2026-08-08T01:00:00+05:00"
    item = normalize_neo(entry)
    assert item is not None
    assert item.closeApproachDateTime == "2026-08-08T01:00:00+05:00"
    assert item.relativeVelocityKmS == 20


def test_fetch_neos_element_count_must_match_objects_sent(monkeypatch) -> None:
    # Issue #144: element_count was never read, so count 100 with no
    # objects served a quiet empty feed as a good sync, and count 0 (or
    # "many") with an object served it anyway. It is checked against
    # the raw entries across the date buckets, not the normalized
    # objects: an entry dropped locally was still sent. A bucket that
    # is not a list is malformed too — it used to be skipped silently,
    # so one object in a dict bucket read as an empty feed, and there
    # is no raw count to check such a bucket against.
    import backend.app.core.config as config_module
    import json

    class FakeSettings:
        nasa_api_key = "test-key"

    class FakeResponse:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    entry = _payload()
    bad_payloads = [
        {"element_count": 100, "near_earth_objects": {}},
        {"element_count": 0, "near_earth_objects": {"2026-08-08": [entry]}},
        {"element_count": "many", "near_earth_objects": {"2026-08-08": [entry]}},
        {"element_count": True, "near_earth_objects": {"2026-08-08": [entry]}},
        {"element_count": 1.9, "near_earth_objects": {"2026-08-08": [entry]}},
        {"element_count": -1, "near_earth_objects": {}},
        {"element_count": 1, "near_earth_objects": {"2026-08-08": entry}},
        {"near_earth_objects": {"2026-08-08": entry}},
    ]
    monkeypatch.setattr(config_module, "settings", FakeSettings())
    for payload in bad_payloads:
        monkeypatch.setattr(
            neo_service,
            "urlopen",
            lambda *args, **kwargs: FakeResponse(json.dumps(payload).encode()),
        )
        neo_service._fetch_neos_cached.cache_clear()
        try:
            with pytest.raises(ValueError, match="malformed data"):
                neo_service._fetch_neos_cached(7, neo_service._key_fingerprint("test-key"), 1)
        finally:
            neo_service._fetch_neos_cached.cache_clear()
    # Count matches the raw entries; one is dropped locally as bad
    # data, so one object is served and that is still a good sync.
    payload = {"element_count": 2,
               "near_earth_objects": {"2026-08-08": [entry, {"id": "bad"}]}}
    monkeypatch.setattr(
        neo_service,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps(payload).encode()),
    )
    neo_service._fetch_neos_cached.cache_clear()
    try:
        items = neo_service._fetch_neos_cached(7, neo_service._key_fingerprint("test-key"), 1)
    finally:
        neo_service._fetch_neos_cached.cache_clear()
    assert [item.id for item in items] == ["3542519"]


def test_fetch_neos_same_object_in_two_buckets_served_once(monkeypatch) -> None:
    # The same object listed under two date buckets came back twice
    # under one id. Dedup on the id, keeping the earliest approach:
    # the later bucket is listed first here on purpose, so plain
    # first-seen would keep the wrong (later) pass.
    import backend.app.core.config as config_module
    import copy
    import json

    class FakeSettings:
        nasa_api_key = "test-key"

    class FakeResponse:
        def __init__(self, data):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    later = _payload()
    later["close_approach_data"][0]["close_approach_date"] = "2026-08-09"
    later["close_approach_data"][0]["close_approach_date_full"] = "2026-Aug-09 12:00"
    earlier = _payload()
    other = _payload(id="999", name="(2099 XX)")
    payload = {"element_count": 3, "near_earth_objects": {
        "2026-08-09": [copy.deepcopy(later)],
        "2026-08-08": [earlier, other],
    }}
    monkeypatch.setattr(config_module, "settings", FakeSettings())
    monkeypatch.setattr(
        neo_service,
        "urlopen",
        lambda *args, **kwargs: FakeResponse(json.dumps(payload).encode()),
    )
    neo_service._fetch_neos_cached.cache_clear()
    try:
        items = neo_service._fetch_neos_cached(7, neo_service._key_fingerprint("test-key"), 1)
    finally:
        neo_service._fetch_neos_cached.cache_clear()
    assert [item.id for item in items] == ["3542519", "999"]
    assert items[0].closeApproachDate == "2026-08-08"
