"""Sensors with a position, each with its latest measurements."""

from typing import Any

from ..ids import to_urn
from ..schemas import Sensor, SensorReading
from ._util import _num, _str, _unwrap

# Spread of the interval, not what the sensor reads.
_SPREAD = ("min", "max", "stddev")
_PARCEL = ("controlledAsset", "hasAgriParcel", "refAgriParcel")


def _text(entity: dict, attr: str) -> str | None:
    return _str(_unwrap(entity.get(attr)))


def _target(entity: dict, attr: str) -> str | None:
    target = _unwrap(entity.get(attr))
    return _str(target[0] if isinstance(target, list) and target else target)


def _parcel(entity: dict) -> str | None:
    for attr in _PARCEL:
        target = _target(entity, attr)
        # A sensor may be on something else than a parcel.
        if target and (not target.startswith("urn:") or target.startswith("urn:ngsi-ld:AgriParcel:")):
            return to_urn(target)
    return None


def _point(entity: dict) -> list[float] | None:
    geo = _unwrap(entity.get("location"))
    if not isinstance(geo, dict) or geo.get("type") != "Point":
        return None
    coords = geo.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        return None
    lng, lat = _num(coords[0]), _num(coords[1])
    return None if lng is None or lat is None else [lng, lat]


def _reading(entity: dict) -> SensorReading | None:
    value, prop = _num(_unwrap(entity.get("numValue"))), _text(entity, "controlledProperty")
    if value is None or prop is None or _text(entity, "measurementType") in _SPREAD:
        return None
    num = entity["numValue"]
    return SensorReading(
        controlledProperty=prop, name=_text(entity, "name") or prop, value=value,
        unitCode=_str(num.get("unitCode")) if isinstance(num, dict) else None,
        dateObserved=_text(entity, "dateObserved"), timeSource=_text(entity, "timeSource"))


def build(devices: list[Any], measurements: list[Any]) -> list[Sensor]:
    readings: dict[str, list[SensorReading]] = {}
    for m in measurements:
        if not isinstance(m, dict):
            continue
        device, reading = _target(m, "refDevice"), _reading(m)
        if device and reading:
            readings.setdefault(device, []).append(reading)
    out = []
    for d in devices:
        if not isinstance(d, dict) or not _str(d.get("id")):
            continue
        point = _point(d)
        if point is None:
            continue
        own = sorted(readings.get(d["id"], []), key=lambda r: (r.controlledProperty, r.name))
        out.append(Sensor(id=d["id"], name=_text(d, "name"), location=point, parcelId=_parcel(d), readings=own))
    return out
