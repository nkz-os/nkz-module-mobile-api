import httpx
import pytest

from app.sources import orion

URL = "/api/mobile/sensors"
ENT = "http://orion:1026/ngsi-ld/v1/entities"
DEV = "urn:ngsi-ld:Device:acmefarm:"
AT = "2026-10-05T10:00:00.000Z"


def prop(value, **kw):
    return {"type": "Property", "value": value, **kw}


def device(i, **kw):
    return {"id": f"{DEV}{i}", "type": "Device", "name": prop(f"Probe {i}"),
            "location": {"type": "GeoProperty", "value": {"type": "Point", "coordinates": [-1.6, 42.8]}},
            "controlledAsset": {"type": "Relationship", "object": "urn:ngsi-ld:AgriParcel:p1"}, **kw}


def measurement(i, name, value=1.5, unit="CEL", kind="mean", controlled=None, suffix="", **kw):
    return {"id": f"urn:ngsi-ld:DeviceMeasurement:acmefarm:{i}:{name}{suffix}", "type": "DeviceMeasurement",
            "refDevice": {"type": "Relationship", "object": f"{DEV}{i}"}, "name": prop(name),
            "numValue": prop(value, unitCode=unit) if unit else prop(value),
            "controlledProperty": prop(controlled or name), "measurementType": prop(kind),
            "dateObserved": prop(AT), "timeSource": prop("device"), **kw}


@pytest.fixture
def broker(respx_mock):
    """A broker with the given entities, served by pages."""
    def serve(devices, measurements):
        stored = {"Device": devices, "DeviceMeasurement": measurements}

        def page(request):
            rows = stored[request.url.params["type"]]
            if isinstance(rows, httpx.Response):
                return rows
            if isinstance(rows, Exception):
                raise rows
            at, n = int(request.url.params["offset"]), int(request.url.params["limit"])
            return httpx.Response(200, json=rows[at:at + n])
        return respx_mock.get(ENT).mock(side_effect=page)
    return serve


def test_a_sensor_carries_its_measurements(client, auth_headers, broker):
    route = broker([device("d1")], [measurement("d1", "windSpeed", 3.2, "MTS")])
    r = client.get(URL, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body.pop("generatedAt")
    assert body == {
        "version": 1, "sources": {"devices": "ok", "measurements": "ok"},
        "sensors": [{
            "id": f"{DEV}d1", "name": "Probe d1", "location": [-1.6, 42.8],
            "parcelId": "urn:ngsi-ld:AgriParcel:p1",
            "readings": [{"controlledProperty": "windSpeed", "name": "windSpeed", "value": 3.2,
                          "unitCode": "MTS", "dateObserved": AT, "timeSource": "device"}]}]}
    assert {c.request.headers["NGSILD-Tenant"] for c in route.calls} == {"acmefarm"}


def test_the_statistics_of_the_interval_are_left_out_by_type_not_by_name(client, auth_headers, broker):
    broker([device("d1")], [measurement("d1", "airTemperature"),
                            *[measurement("d1", "airTemperature", kind=k, suffix=k) for k in ("min", "max", "stddev")],
                            measurement("d1", "precipitation", kind="last"), measurement("d1", "leafMax")])
    readings = client.get(URL, headers=auth_headers).json()["sensors"][0]["readings"]
    assert [x["name"] for x in readings] == ["airTemperature", "leafMax", "precipitation"]


def test_two_measurements_of_one_property_are_told_apart_by_name(client, auth_headers, broker):
    broker([device("d1")], [measurement("d1", f"stemDiameterVariation{n}", n, "4H", controlled="stemDiameterVariation")
                            for n in (2, 1)])
    readings = client.get(URL, headers=auth_headers).json()["sensors"][0]["readings"]
    assert [(x["controlledProperty"], x["name"], x["value"]) for x in readings] == [
        ("stemDiameterVariation", "stemDiameterVariation1", 1), ("stemDiameterVariation", "stemDiameterVariation2", 2)]


def test_what_is_missing_is_null_and_never_supplied(client, auth_headers, broker):
    bare = measurement("d1", "soilMoisture", unit=None)
    for k in ("dateObserved", "timeSource", "name"):
        del bare[k]
    broker([device("d1", name=None, controlledAsset=None)], [bare])
    sensor = client.get(URL, headers=auth_headers).json()["sensors"][0]
    assert sensor["name"] is None and sensor["parcelId"] is None
    assert sensor["readings"] == [{"controlledProperty": "soilMoisture", "name": "soilMoisture", "value": 1.5,
                                   "unitCode": None, "dateObserved": None, "timeSource": None}]


def test_unusable_entities_do_not_break_the_list(client, auth_headers, broker):
    broker([device("d1"), device("nowhere", location=None), "junk"],
           [measurement("gone", "airTemperature"),                     # its Device no longer exists
            measurement("d1", "noNumber", "12"), measurement("d1", "aBoolean", True), "junk",
            measurement("d1", "humidity", controlledProperty=None)])
    body = client.get(URL, headers=auth_headers).json()
    assert [(s["id"], s["readings"]) for s in body["sensors"]] == [(f"{DEV}d1", [])]


@pytest.mark.parametrize("parcel", [{"hasAgriParcel": {"object": ["urn:ngsi-ld:AgriParcel:p2"]}},
                                    {"refAgriParcel": {"object": "p2"}}])
def test_the_parcel_is_read_from_its_older_names_too(client, auth_headers, broker, parcel):
    broker([device("d1", controlledAsset=None, **parcel)], [])
    assert client.get(URL, headers=auth_headers).json()["sensors"][0]["parcelId"] == "urn:ngsi-ld:AgriParcel:p2"


@pytest.mark.parametrize("older, expected", [({}, None),
                                             ({"refAgriParcel": {"object": "p2"}}, "urn:ngsi-ld:AgriParcel:p2")])
def test_a_sensor_on_something_else_is_not_given_that_as_its_parcel(client, auth_headers, broker, older, expected):
    broker([device("d1", controlledAsset={"object": "urn:ngsi-ld:AgriGreenhouse:g1"}, **older)], [])
    assert client.get(URL, headers=auth_headers).json()["sensors"][0]["parcelId"] == expected


def test_both_lists_are_read_to_the_end(client, auth_headers, broker, monkeypatch):
    monkeypatch.setattr(orion, "_SENSOR_PAGE", 2)
    ids = [f"d{i}" for i in range(5)]
    broker([device(i) for i in ids], [measurement(i, n) for i in ids for n in ("airTemperature", "humidity")])
    sensors = client.get(URL, headers=auth_headers).json()["sensors"]
    assert [(s["id"][-2:], len(s["readings"])) for s in sensors] == [(i, 2) for i in ids]


# The broker answers 404 to a list when nothing was ever stored for the tenant.
@pytest.mark.parametrize("nothing", [[], httpx.Response(404)])
def test_no_sensors_is_an_answer(client, auth_headers, broker, nothing):
    broker(nothing, nothing)
    body = client.get(URL, headers=auth_headers).json()
    assert body["sensors"] == [] and body["sources"] == {"devices": "empty", "measurements": "empty"}


@pytest.mark.parametrize("fault, status", [(httpx.Response(500), "failed"), (httpx.ReadTimeout("x"), "timeout")])
def test_without_measurements_the_sensors_are_served_and_it_says_so(client, auth_headers, broker, fault, status):
    broker([device("d1")], fault)
    r = client.get(URL, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["sources"] == {"devices": "ok", "measurements": status}
    assert r.json()["sensors"][0]["readings"] == []


@pytest.mark.parametrize("fault", [httpx.Response(500), httpx.ReadTimeout("x")])
def test_without_devices_it_fails_instead_of_saying_there_are_none(client, auth_headers, broker, fault):
    broker(fault, [measurement("d1", "airTemperature")])
    r = client.get(URL, headers=auth_headers)
    assert r.status_code == 503 and r.json() == {"error": "sensors_unavailable"}


def test_it_needs_an_identity(client, broker):
    broker([], [])
    assert client.get(URL).status_code == 401
