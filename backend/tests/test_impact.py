import json

from fastapi.testclient import TestClient

from backend.app.models.impact import NearEarthObject
from backend.app.services.fireball_service import normalize_fireball
import backend.app.services.fireball_service as fireball_service
from backend.app.services.neo_service import normalize_neo
import backend.app.api.impact as impact_api
from backend.main import app


def neo_payload(hazardous: bool = True) -> dict:
    return {
        "id": "3542519", "name": "(2010 PK9)", "nasa_jpl_url": "https://example.test/neo",
        "is_potentially_hazardous_asteroid": hazardous,
        "estimated_diameter": {"kilometers": {"estimated_diameter_min": 0.1, "estimated_diameter_max": 0.2}},
        "close_approach_data": [{"close_approach_date": "2026-08-08", "close_approach_date_full": "2026-Aug-08 12:00", "relative_velocity": {"kilometers_per_second": "12.5"}, "miss_distance": {"kilometers": "384400", "lunar": "1.0"}, "orbiting_body": "Earth"}],
    }


def test_neo_normalization() -> None:
    item = normalize_neo(neo_payload())
    assert item is not None
    assert item.estimatedDiameterMaxKm == 0.2
    assert item.relativeVelocityKmS == 12.5
    assert item.potentiallyHazardous is True


def test_hazardous_filtering(monkeypatch) -> None:
    items = [normalize_neo(neo_payload(True)), normalize_neo({**neo_payload(False), "id": "safe"})]
    monkeypatch.setattr(impact_api, "fetch_neos", lambda *_args: items)
    response = TestClient(app).get("/impact/neos?hazardous=true")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["neos"][0]["potentiallyHazardous"] is True


def test_min_diameter_filter_falls_back_to_min_estimate(monkeypatch) -> None:
    # An object with no maximum diameter but a known minimum still has a
    # size: the filter used to drop it outright instead of falling back.
    no_max = {**neo_payload(True), "id": "no-max"}
    no_max["estimated_diameter"] = {"kilometers": {"estimated_diameter_min": 0.1, "estimated_diameter_max": None}}
    items = [normalize_neo(no_max), normalize_neo(neo_payload(True))]
    monkeypatch.setattr(impact_api, "fetch_neos", lambda *_args: items)
    response = TestClient(app).get("/impact/neos?min_diameter_km=0.05")
    assert response.status_code == 200
    assert response.json()["total"] == 2
    response = TestClient(app).get("/impact/neos?min_diameter_km=0.15")
    assert response.json()["total"] == 1
    assert response.json()["neos"][0]["id"] == "3542519"


def test_fireball_normalization() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "S", "20", "W", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == -10
    assert item.longitude == -20
    assert item.velocityKmS == 5


def test_fireball_normalization_treats_overflowing_velocity_as_no_data() -> None:
    # Velocity components of 1e200 each are finite inputs, but their
    # squares overflow to inf — and an inf velocity breaks strict JSON
    # serialization of the whole feed. It reads as no velocity instead.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "2.5", "0.1", "1e200", "1e200", "1e200"])
    assert item is not None
    assert item.velocityKmS is None
    assert item.latitude == 10
    assert item.longitude == 20


def test_fireball_normalization_signed_coordinates() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    # JPL sometimes returns already-signed values alongside the direction
    # flag; the flag must win instead of flipping into the wrong hemisphere.
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "-10", "S", "-20", "W", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == -10
    assert item.longitude == -20
    assert "S" in (item.locationDescription or "")
    assert "W" in (item.locationDescription or "")


def test_upstream_failure_returns_structured_error(monkeypatch) -> None:
    monkeypatch.setattr(impact_api, "fetch_neos", lambda *_args: (_ for _ in ()).throw(TimeoutError("timed out")))
    payload = TestClient(app).get("/api/impact/neos").json()
    assert payload["neos"] == []
    assert payload["source"] == "unavailable"
    assert payload["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_impact_parameter_validation() -> None:
    assert TestClient(app).get("/impact/neos?days=8").status_code == 422
    assert TestClient(app).get("/impact/fireballs?days=0").status_code == 422
    # The fireballs window is capped at a year by the service, so the
    # query bound must match it: a wider ask used to be accepted and
    # silently served as 365 days of data.
    assert TestClient(app).get("/impact/fireballs?days=366").status_code == 422


def test_fireball_min_energy_must_be_finite(monkeypatch) -> None:
    # min_energy had a floor but no ceiling, so inf (and 1e400, which
    # parses to inf) was accepted, filtered out every event, and
    # answered 200 with an empty feed. The diameter filter already
    # 422s on non-finite input via its cap; this one should too,
    # without capping a large-but-finite threshold.
    monkeypatch.setattr(impact_api, "fetch_fireballs", lambda *_args: [])
    client = TestClient(app)
    for value in ("inf", "-inf", "nan", "1e400"):
        assert client.get(f"/impact/fireballs?min_energy={value}").status_code == 422
    assert client.get("/impact/fireballs?min_energy=1e308").status_code == 200


def test_fireball_normalization_rejects_incomplete_rows() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    # missing energy -> rejected
    assert normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "", "0.1", "3", "4", "0"]) is None
    # missing impact energy -> rejected
    assert normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "2.5", "", "3", "4", "0"]) is None
    # missing timestamp -> rejected
    assert normalize_fireball(fields, ["", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]) is None


def test_fireball_trailing_whitespace_timestamp_is_stripped() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03 ", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03Z"


def test_fireball_garbage_timestamp_is_rejected() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    # Not a date at all, and a date-shaped string with impossible values:
    # neither may normalize into a garbage dateTime.
    assert normalize_fireball(fields, ["not-a-date", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]) is None
    assert normalize_fireball(fields, ["2026-13-45 99:99:99", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]) is None
    assert normalize_fireball(fields, ["   ", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]) is None


def test_neo_normalization_rejects_missing_approach() -> None:
    assert normalize_neo({"id": "1", "name": "NoApproach"}) is None
    assert normalize_neo({**neo_payload(), "close_approach_data": []}) is None


def test_neo_normalization_tolerates_null_nested_objects() -> None:
    payload = neo_payload()
    payload["estimated_diameter"] = None
    payload["close_approach_data"] = [{
        "close_approach_date": "2026-08-08",
        "relative_velocity": None,
        "miss_distance": None,
    }]
    item = normalize_neo(payload)
    assert item is not None
    assert item.estimatedDiameterMinKm is None
    assert item.estimatedDiameterMaxKm is None
    assert item.relativeVelocityKmS is None
    assert item.missDistanceKm is None


def test_neo_normalization_falls_back_to_name_and_date_for_id() -> None:
    # Issue #104: an id-less object keeps a stable id built from its
    # name and approach date, not the bare date other id-less objects
    # on the same date would share.
    payload = neo_payload()
    del payload["id"]
    item = normalize_neo(payload)
    assert item is not None
    assert item.id == "(2010 PK9)-2026-08-08"


class _FakeJsonResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


def _fireball_payload(count):
    return {
        "count": count,
        "fields": ["date", "energy", "impact-e"],
        "data": [["2026-08-01 01:02:03", "2.5", "0.1"]],
    }


def test_fireball_malformed_count_returns_structured_error(monkeypatch) -> None:
    # A non-numeric JPL "count" is malformed data: it must surface as the
    # generic upstream error, not leak out as an unhandled 500.
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(_fireball_payload("many")).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=31").json()
    assert body["fireballs"] == []
    assert body["source"] == "unavailable"
    assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_fireball_boolean_count_returns_structured_error(monkeypatch) -> None:
    # Issue #109: int(True) == 1, so a boolean JPL "count" used to pass
    # validation and report one event from a payload that never counted
    # any. A bool is not a count — it is malformed data like "many".
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(_fireball_payload(True)).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=31").json()
    assert body["fireballs"] == []
    assert body["source"] == "unavailable"
    assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_fireball_negative_or_fractional_count_returns_structured_error(monkeypatch) -> None:
    # Issue #138: the count was checked for bool/non-numeric, but int()
    # happily took -1 (served as a good sync with the rows attached),
    # -0.5 (truncated to 0, a quiet empty feed), and 1.9 (truncated
    # to 1). A count cannot be negative or fractional, so all three
    # are malformed data like "many" already is.
    for bad_count in (-1, -0.5, 1.9):
        monkeypatch.setattr(
            fireball_service,
            "urlopen",
            lambda *args, **kwargs: _FakeJsonResponse(json.dumps(_fireball_payload(bad_count)).encode()),
        )
        fireball_service._fetch_fireballs_cached.cache_clear()
        body = TestClient(app).get("/api/impact/fireballs?days=33").json()
        assert body["fireballs"] == []
        assert body["source"] == "unavailable"
        assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    # An integral float count is still a count and keeps working.
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(_fireball_payload(1.0)).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=33").json()
    assert len(body["fireballs"]) == 1
    assert body["error"] is None


def test_fireball_zero_count_returns_empty_without_error(monkeypatch) -> None:
    # A real zero-count payload carries no rows: _fireball_payload(0)
    # still has one, which is a count/rows mismatch (see below), not
    # an empty feed.
    payload = {**_fireball_payload(0), "data": []}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=32").json()
    assert body["fireballs"] == []
    assert body["source"] == "live-or-cache"
    assert body["error"] is None


def test_fireball_count_disagreeing_with_rows_is_malformed(monkeypatch) -> None:
    # The count was validated on its own but never against the rows:
    # count 100 with no data served a quiet empty feed as a good sync,
    # and count 1 with two rows served both. The request sends no
    # limit/pagination, so count has to be the number of rows sent.
    # It is checked against the raw rows, not the normalized events:
    # a row normalize_fireball drops locally is still a sent row.
    row = ["2026-08-01 01:02:03", "2.5", "0.1"]
    other_row = ["2026-08-02 01:02:03", "2.5", "0.1"]
    for count, rows in ((100, []), (1, [row, other_row]), (0, [row])):
        payload = {"count": count, "fields": ["date", "energy", "impact-e"], "data": rows}
        monkeypatch.setattr(
            fireball_service,
            "urlopen",
            lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
        )
        fireball_service._fetch_fireballs_cached.cache_clear()
        body = TestClient(app).get("/api/impact/fireballs?days=34").json()
        assert body["fireballs"] == []
        assert body["source"] == "unavailable"
        assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    # Count matches the raw rows; one row is dropped locally as bad
    # data, so one event is served and that is still a good sync.
    payload = {"count": 2, "fields": ["date", "energy", "impact-e"],
               "data": [row, ["not-a-date", "x", "y"]]}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=34").json()
    assert len(body["fireballs"]) == 1
    assert body["error"] is None


def test_fireball_underscore_string_count_is_malformed(monkeypatch) -> None:
    # int("1_0") is 10 via Python digit grouping, so a string count
    # with an underscore passed every count check and, with ten rows,
    # served as a good sync. Every other numeric parser here rejects
    # underscores for exactly this reason (#131 family); the count is
    # malformed data like "many" already is.
    row = ["2026-08-01 01:02:03", "2.5", "0.1"]
    payload = {"count": "1_0", "fields": ["date", "energy", "impact-e"],
               "data": [row] * 10}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=35").json()
    assert body["fireballs"] == []
    assert body["source"] == "unavailable"
    assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    # A plain numeric string count still works.
    payload = {**_fireball_payload("1")}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=35").json()
    assert len(body["fireballs"]) == 1
    assert body["error"] is None


def test_fireball_fields_header_must_carry_required_columns(monkeypatch) -> None:
    # "fields" was only checked to be a list of strings. An empty
    # header, or one missing a column normalize_fireball requires
    # (date/energy/impact-e), dropped every row and served an empty
    # feed as a good sync; a duplicated column silently let the
    # last copy win in the row dict. All three are malformed data,
    # like a bad count already is — including at count 0, the way
    # the other shape checks run before the empty-feed shortcut.
    bad_payloads = (
        {"count": 1, "fields": [], "data": [[]]},
        {"count": 0, "fields": [], "data": []},
        {"count": 1, "fields": ["energy", "impact-e"], "data": [["2.5", "0.1"]]},
        {"count": 1, "fields": ["date", "impact-e"],
         "data": [["2026-08-01 01:02:03", "0.1"]]},
        {"count": 1, "fields": ["date", "energy"],
         "data": [["2026-08-01 01:02:03", "2.5"]]},
        {"count": 1, "fields": ["date", "date", "energy", "impact-e"],
         "data": [["garbage", "2026-08-01 01:02:03", "2.5", "0.1"]]},
        {"count": 1, "fields": ["date", "energy", "energy", "impact-e"],
         "data": [["2026-08-01 01:02:03", "999", "2.5", "0.1"]]},
    )
    for payload in bad_payloads:
        monkeypatch.setattr(
            fireball_service,
            "urlopen",
            lambda *args, _payload=payload, **kwargs: _FakeJsonResponse(json.dumps(_payload).encode()),
        )
        fireball_service._fetch_fireballs_cached.cache_clear()
        body = TestClient(app).get("/api/impact/fireballs?days=36").json()
        assert body["fireballs"] == []
        assert body["source"] == "unavailable"
        assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"
    # Extra columns and a different column order are still fine:
    # only the required columns have to be there, exactly once.
    payload = {"count": 1, "fields": ["energy", "date", "impact-e", "lat"],
               "data": [["2.5", "2026-08-01 01:02:03", "0.1", "10"]]}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=36").json()
    assert len(body["fireballs"]) == 1
    assert body["error"] is None


def test_fireball_duplicate_row_served_once(monkeypatch) -> None:
    # The id is built as a dedup key, but nothing deduped on it: the
    # same row sent twice came back as two events under one id,
    # inflating the feed total. First copy wins; a distinct row
    # alongside still serves.
    row = ["2026-08-01 01:02:03", "2.5", "0.1"]
    payload = {"count": 3, "fields": ["date", "energy", "impact-e"],
               "data": [row, list(row), ["2026-08-02 01:02:03", "3.5", "0.2"]]}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(payload).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=37").json()
    assert body["error"] is None
    assert [event["id"] for event in body["fireballs"]] == [
        "2026-08-01T01-02-03", "2026-08-02T01-02-03"]
    assert body["total"] == 2


def test_fireball_days_clamped_before_cache_key(monkeypatch) -> None:
    # days=0 and days=1 request the same upstream range, so they must share a
    # single lru_cache entry instead of issuing duplicate upstream calls.
    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append(args)
        return _FakeJsonResponse(json.dumps(_fireball_payload(1)).encode())

    monkeypatch.setattr(fireball_service, "urlopen", fake_urlopen)
    fireball_service._fetch_fireballs_cached.cache_clear()
    first = fireball_service.fetch_fireballs(0, 12345)
    second = fireball_service.fetch_fireballs(1, 12345)
    assert first == second
    assert len(first) == 1
    assert len(calls) == 1


def test_fetch_fireballs_caps_days_at_one_year(monkeypatch) -> None:
    # Issue #101: the service caps the window at a year, so a huge days
    # value asks CNEOS for one year back instead of a decade of rows.
    from datetime import date, datetime, timezone
    from urllib.parse import parse_qs, urlparse

    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append(args)
        return _FakeJsonResponse(json.dumps(_fireball_payload(1)).encode())

    monkeypatch.setattr(fireball_service, "urlopen", fake_urlopen)
    fireball_service._fetch_fireballs_cached.cache_clear()
    try:
        items = fireball_service.fetch_fireballs(4000, 12345)
    finally:
        fireball_service._fetch_fireballs_cached.cache_clear()
    assert len(items) == 1
    assert len(calls) == 1
    query = parse_qs(urlparse(calls[0][0].full_url).query)
    start = date.fromisoformat(query["date-min"][0])
    assert (datetime.now(timezone.utc).date() - start).days == 365


def test_fireball_non_dict_payload_returns_structured_error(monkeypatch) -> None:
    # A non-object JPL payload is malformed data: it must surface as the
    # generic upstream error, not as a successful sync with zero fireballs.
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(["not", "a", "dict"]).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    body = TestClient(app).get("/api/impact/fireballs?days=33").json()
    assert body["fireballs"] == []
    assert body["source"] == "unavailable"
    assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_fireball_non_string_field_name_returns_structured_error(monkeypatch) -> None:
    # A non-string entry in the JPL "fields" list is malformed data: the
    # row mapping builds a dict from the column names, and an unhashable
    # entry raised TypeError there — which the endpoint does not catch,
    # so the whole feed 500ed instead of answering with the generic
    # upstream error. The payload must surface as malformed, like a
    # non-numeric count already does.
    bad_fields = {"count": 1, "fields": ["date", {"column": "energy"}, "impact-e"],
                  "data": [["2026-08-01 01:02:03", "2.5", "0.1"]]}
    monkeypatch.setattr(
        fireball_service,
        "urlopen",
        lambda *args, **kwargs: _FakeJsonResponse(json.dumps(bad_fields).encode()),
    )
    fireball_service._fetch_fireballs_cached.cache_clear()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/api/impact/fireballs?days=31")
            body = response.json()
    finally:
        fireball_service._fetch_fireballs_cached.cache_clear()
    assert response.status_code == 200
    assert body["fireballs"] == []
    assert body["source"] == "unavailable"
    assert body["error"]["code"] == "UPSTREAM_UNAVAILABLE"


def test_fireball_negative_energy_and_altitude_are_no_data() -> None:
    # Radiated energy and impact energy cannot be negative, and a fireball
    # below sea level is not a location in the sky: negative readings are
    # bad data, not measurements. Energy is required, so a negative one
    # skips the row the way a missing one does; altitude is optional, so
    # a negative one just becomes no altitude and the row stays. Zero is
    # not negative and still parses.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    assert normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "-2.5", "0.1", "3", "4", "0"]) is None
    assert normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "2.5", "-0.1", "3", "4", "0"]) is None
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "-500", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.altitudeKm is None
    assert item.energy == 2.5
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "0", "0", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.altitudeKm == 0
    assert item.energy == 0


def test_fireball_normalization_does_not_double_stamp_timezone() -> None:
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    row = ["2026-08-01T01:02:03Z", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]
    item = normalize_fireball(fields, row)
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03Z"
    row[0] = "2026-08-01 01:02:03+00:00"
    item = normalize_fireball(fields, row)
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03+00:00"
    row[0] = "2026-08-01 01:02:03"
    item = normalize_fireball(fields, row)
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03Z"


def test_fireball_timestamp_with_spaced_offset_keeps_the_offset() -> None:
    # Issue #102: the timestamp used to have every space replaced with
    # "T", so a stamp with a space before its offset
    # ("... 01:02:03 +00:00") became "...T01:02:03T+00:00" and the row
    # was dropped as garbage. Only the date/time separator is replaced
    # now, so the offset survives and the id matches the other notations
    # of the same instant.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03 +00:00", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03 +00:00"
    assert item.id == "2026-08-01T01-02-03-10.0-20.0"


def test_fireball_fractional_timestamp_with_spaced_offset_is_kept() -> None:
    # Issue #128: a stamp with fractional seconds and a spaced offset
    # ("...T01:02:03.5 +00:00") is valid ISO-8601, but
    # datetime.fromisoformat rejects the space before the offset once
    # fractions are present, so the row was dropped as garbage. The row
    # survives with its timestamp, and the id carries the fractional
    # second like the other notations of the same instant carry theirs.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01T01:02:03.5 +00:00", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03.5 +00:00"
    assert item.id == "2026-08-01T01-02-03.5-10.0-20.0"
    # Same shape with a space separator instead of the T, and with the
    # fractional second but no offset at all: both must survive too.
    item = normalize_fireball(fields, ["2026-08-01 01:02:03.5 +00:00", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03.5 +00:00"
    item = normalize_fireball(fields, ["2026-08-01 01:02:03.5", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03.5Z"


def test_fireball_id_derives_from_normalized_datetime() -> None:
    # The id slug must come from the already-normalized dateTime, not the raw
    # upstream stamp: a bare "Z" designator must not leak into the id, and
    # equivalent notations of the same instant must produce the same id.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    cases = [
        ("2026-08-01 01:02:03", "2026-08-01T01:02:03Z", "2026-08-01T01-02-03-10.0-20.0"),
        ("2026-08-01T01:02:03Z", "2026-08-01T01:02:03Z", "2026-08-01T01-02-03-10.0-20.0"),
        ("2026-08-01 01:02:03+00:00", "2026-08-01T01:02:03+00:00", "2026-08-01T01-02-03-10.0-20.0"),
    ]
    for stamp, expected_datetime, expected_id in cases:
        item = normalize_fireball(fields, [stamp, "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
        assert item is not None
        assert item.dateTime == expected_datetime
        assert item.id == expected_id


def test_fireball_id_slug_ignores_offset_notation() -> None:
    # A numeric UTC offset is a formatting detail of the same instant, not a
    # different event: every notation of it must produce one stable id.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    stamps = [
        "2026-08-01 01:02:03",
        "2026-08-01T01:02:03Z",
        "2026-08-01T01:02:03z",
        "2026-08-01 01:02:03+00:00",
        "2026-08-01 01:02:03+0000",
    ]
    ids = set()
    for stamp in stamps:
        item = normalize_fireball(fields, [stamp, "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
        assert item is not None
        ids.add(item.id)
    assert ids == {"2026-08-01T01-02-03-10.0-20.0"}


def test_fireball_normalization_handles_bare_two_digit_offset() -> None:
    # A bare two-digit offset ("+05") is a real ISO-8601 designator: stamping
    # it with "Z" would produce a malformed "...+05Z". The designator must be
    # left intact and must not leak into the stable id slug.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    row = ["2026-08-01 01:02:03+05", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]
    item = normalize_fireball(fields, row)
    assert item is not None
    assert item.dateTime == "2026-08-01T01:02:03+05"
    assert item.id == "2026-08-01T01-02-03-10.0-20.0"


def test_fireball_id_rounds_coordinates_to_three_decimals() -> None:
    # Issue #60: the coordinate suffix in the id is a stable dedup key, so
    # different float precisions of the same coordinates from the upstream
    # feed must all produce the same id.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    rows = [
        ["2026-08-01 01:02:03", "38.128475", "N", "118.499999", "W", "30", "2.5", "0.1", "3", "4", "0"],
        ["2026-08-01 01:02:03", "38.128", "N", "118.5", "W", "30", "2.5", "0.1", "3", "4", "0"],
        ["2026-08-01 01:02:03", "38.1284750", "N", "118.4999990", "W", "30", "2.5", "0.1", "3", "4", "0"],
    ]
    ids = set()
    for row in rows:
        item = normalize_fireball(fields, row)
        assert item is not None
        ids.add(item.id)
    assert ids == {"2026-08-01T01-02-03-38.128-118.5"}


def test_fireball_normalization_tolerates_flag_case_and_whitespace() -> None:
    # Direction flags arrive in whatever case/whitespace the feed used;
    # a lowercase "s" or padded " W " used to be compared raw and silently
    # dropped, plotting the event in the wrong hemisphere.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", " s ", "20", "w", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == -10
    assert item.longitude == -20


def test_fireball_out_of_range_coordinates_are_no_data() -> None:
    # Issue #117: a latitude outside +/-90 or a longitude outside +/-180
    # is not a location — the feed occasionally carries a bad coordinate,
    # and serving it plots the event off the map. The bad reading is no
    # data, the way a missing coordinate already is; the good one stays,
    # and the id carries no coordinate suffix without a location.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "200", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude is None
    assert item.longitude == 20
    assert item.locationDescription is None
    assert item.id == "2026-08-01T01-02-03"
    # The range check runs after the direction flag, so a flagged value
    # is judged as served: 200 S is -200, still out of range.
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "200", "S", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude is None
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "400", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == 10
    assert item.longitude is None
    assert item.locationDescription is None
    # Boundary values are real locations: the poles and the antimeridian stay.
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "90", "N", "180", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == 90
    assert item.longitude == 180
    assert item.locationDescription is not None


def test_fireball_north_east_flags_win_over_signed_coordinates() -> None:
    # The direction flag must win over an already-signed value (see the
    # signed-coordinates test above), but only S/W were applied: a
    # "-10" latitude flagged N stayed -10 and plotted in the southern
    # hemisphere the flag says it is not in. N/E force the positive
    # sign the same way S/W force the negative one.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "-10", "N", "-20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == 10
    assert item.longitude == 20
    assert "N" in (item.locationDescription or "")
    assert "E" in (item.locationDescription or "")


def test_fireball_date_only_timestamp_is_rejected() -> None:
    # A bare date carries no time of day, but fromisoformat reads it
    # as midnight and TZ_SUFFIX even matched the "-01" day as a zone
    # offset, so the row was served with dateTime "2026-08-01" and an
    # id slug of "2026-08" with the day eaten. CNEOS stamps always
    # carry a time; a date-only row is malformed, like a garbage one.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    for stamp in ("2026-08-01", "2026-08-01Z", "2026-08-01+00:00"):
        assert normalize_fireball(fields, [stamp, "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"]) is None
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "10", "N", "20", "E", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None and item.id.startswith("2026-08-01T01-02-03")


def test_fireball_location_hemisphere_matches_rounded_value() -> None:
    # Just south/west of the equator/meridian (-0.04) the value rounds
    # to 0.0 at one decimal but kept the S/W letter from the sign, so
    # the label read "0.0° S, 0.0° W". The hemisphere has to follow the
    # rounded value that is actually shown; a value that still rounds
    # away from zero keeps its real hemisphere.
    fields = ["date", "lat", "lat-dir", "lon", "lon-dir", "alt", "energy", "impact-e", "vx", "vy", "vz"]
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "0.04", "S", "0.04", "W", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.latitude == -0.04
    assert item.longitude == -0.04
    assert item.locationDescription == "0.0° N, 0.0° E"
    item = normalize_fireball(fields, ["2026-08-01 01:02:03", "0.06", "S", "0.06", "W", "30", "2.5", "0.1", "3", "4", "0"])
    assert item is not None
    assert item.locationDescription == "0.1° S, 0.1° W"
