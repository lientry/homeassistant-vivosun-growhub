from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .const import (
    SENSOR_KEY_BOX_HUMI,
    SENSOR_KEY_BOX_TEMP,
    SENSOR_KEY_BOX_VPD,
    SENSOR_KEY_CORE_TEMP,
    SENSOR_KEY_HEATER_OUTPUT,
    SENSOR_KEY_HUMIDIFIER_OUTPUT,
    SENSOR_KEY_INSIDE_HUMI,
    SENSOR_KEY_INSIDE_TEMP,
    SENSOR_KEY_INSIDE_VPD,
    SENSOR_KEY_OUTSIDE_HUMI,
    SENSOR_KEY_OUTSIDE_TEMP,
    SENSOR_KEY_OUTSIDE_VPD,
    SENSOR_KEY_PROBE_HUMI,
    SENSOR_KEY_PROBE_TEMP,
    SENSOR_KEY_PROBE_VPD,
    SENSOR_KEY_RSSI,
    SENSOR_KEY_WATER_LEVEL,
    SENSOR_UNAVAILABLE_SENTINEL,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

MODEL_A10 = "VSPLUGA10"
MODEL_A22 = "VSPLUGA22"
MODEL_E25 = "VSCTL002"
MODEL_E42 = "VSCTL001"
MODEL_E42A = "VSCTLE42A"
MODEL_E42AP = "VSCTLE42AP"
MODEL_VGROW = "VSCTLY18"
MODEL_X42 = "VSCTLX42"
MODEL_H05 = "VSHUMH05"
MODEL_THB1 = "VSTHB1"
MODEL_W70 = "VSHTW70"
MODEL_W72 = "VSHTW72"
STATE_HEATER_MODELS = frozenset({MODEL_W70, MODEL_W72})
OUTPUT_KEYS = {
    MODEL_W70: SENSOR_KEY_HEATER_OUTPUT,
    MODEL_W72: SENSOR_KEY_HEATER_OUTPUT,
    MODEL_H05: SENSOR_KEY_HUMIDIFIER_OUTPUT,
}
# Models confirmed to publish timestamped readings on their data-log topic.
_LIVE_TELEMETRY_MODELS = frozenset({MODEL_A22, MODEL_H05, MODEL_W70, MODEL_W72})
THB1_GROUP = 6
S04_LIGHT_MAX = 4096
S04_REPORTED_KEYS = frozenset({"pCo2", "pLgt"})
OUTLET = "outlet"

_EXACT_MODEL_TYPES: dict[str, str] = {
    MODEL_A10: OUTLET,
    MODEL_A22: OUTLET,
    "VSSBS40": "vseed",
    "VSACA08": "air_conditioner",
    MODEL_THB1: "aerolab",
    MODEL_W70: "heater",
    MODEL_W72: "heater",
}

_PROBE = frozenset({SENSOR_KEY_PROBE_TEMP, SENSOR_KEY_PROBE_HUMI, SENSOR_KEY_PROBE_VPD})
_BUILTIN = frozenset({SENSOR_KEY_BOX_TEMP, SENSOR_KEY_BOX_HUMI, SENSOR_KEY_BOX_VPD})
_INSIDE = frozenset({SENSOR_KEY_INSIDE_TEMP, SENSOR_KEY_INSIDE_HUMI, SENSOR_KEY_INSIDE_VPD})
_OUTSIDE = frozenset({SENSOR_KEY_OUTSIDE_TEMP, SENSOR_KEY_OUTSIDE_HUMI, SENSOR_KEY_OUTSIDE_VPD})
_DIAGNOSTICS = frozenset({SENSOR_KEY_CORE_TEMP, SENSOR_KEY_RSSI})

_SENSORS_BY_TYPE: dict[str, frozenset[str]] = {
    "controller": _INSIDE | _OUTSIDE | _DIAGNOSTICS,
    "dehumidifier": _PROBE,
    "humidifier": _PROBE | {SENSOR_KEY_WATER_LEVEL, SENSOR_KEY_CORE_TEMP},
    "heater": _PROBE,
    "air_conditioner": _PROBE,
    "curing_box": _PROBE | _OUTSIDE | _DIAGNOSTICS,
}

_SENSORS_BY_MODEL = {
    MODEL_A22: _PROBE,
    MODEL_E25: _DIAGNOSTICS,
    MODEL_H05: _SENSORS_BY_TYPE["humidifier"] - {SENSOR_KEY_WATER_LEVEL},
    MODEL_THB1: _PROBE | _BUILTIN | {"bat", "brssi"},
}


@dataclass(frozen=True)
class ClimateSource:
    role: Literal["probe", "built_in"]
    registry_prefix: str
    rest_prefixes: tuple[str, ...]
    mqtt_prefixes: tuple[str, ...]

    @property
    def label(self) -> str:
        return "Probe" if self.role == "probe" else "Built-in"

    def reading_key(self, quantity: str) -> str:
        return f"{self.role}_{quantity}"


_CLIMATE_QUANTITIES = {"Temp": "temperature", "Humi": "humidity", "Vpd": "vpd"}
_INSIDE_OUTSIDE_CLIMATE = (
    ClimateSource("probe", "in", ("in", "p"), ("in", "p")),
    ClimateSource("built_in", "out", ("out", "b"), ("out", "b")),
)
_PROBE_BUILTIN_CLIMATE = (
    ClimateSource("probe", "in", ("p", "in"), ("p", "in")),
    ClimateSource("built_in", "out", ("b", "out"), ("b", "out")),
)
_CLIMATE_SOURCES: dict[str, tuple[ClimateSource, ...]] = {
    MODEL_E42: _INSIDE_OUTSIDE_CLIMATE,
    MODEL_E42A: _INSIDE_OUTSIDE_CLIMATE,
    MODEL_E42AP: _PROBE_BUILTIN_CLIMATE,
    MODEL_X42: _PROBE_BUILTIN_CLIMATE,
    MODEL_THB1: (
        ClimateSource("probe", "p", ("p",), ("p",)),
        ClimateSource("built_in", "b", ("b",), ("b",)),
    ),
}


def climate_source(model: str, key: str) -> ClimateSource | None:
    return next(
        (source for source in _CLIMATE_SOURCES.get(model, ())
         if key in (f"{source.registry_prefix}{suffix}" for suffix in _CLIMATE_QUANTITIES)),
        None,
    )


def normalize_climate(
    model: str, values: Mapping[str, int | None], *, transport: Literal["rest", "mqtt"],
) -> dict[str, int | None]:
    result = dict(values)
    for source in _CLIMATE_SOURCES.get(model, ()):
        prefixes = source.rest_prefixes if transport == "rest" else source.mqtt_prefixes
        for suffix, quantity in _CLIMATE_QUANTITIES.items():
            keys = tuple(f"{prefix}{suffix}" for prefix in prefixes)
            if not any(key in values for key in keys):
                continue
            result[source.reading_key(quantity)] = next(
                (value for key in keys if type(value := values.get(key)) is int
                 and value != SENSOR_UNAVAILABLE_SENTINEL),
                None,
            )
            for key in keys:
                result.pop(key, None)
    return result


def sensor_keys(device_type: str, model_token: str) -> frozenset[str]:
    keys = _SENSORS_BY_MODEL.get(model_token, _SENSORS_BY_TYPE.get(device_type, frozenset()))
    return keys | {OUTPUT_KEYS[model_token]} if model_token in OUTPUT_KEYS else keys


def publishes_live_telemetry(device_type: str, model_token: str) -> bool:
    return device_type == "controller" or model_token in _LIVE_TELEMETRY_MODELS


def infer_device_type(name: str, model: str = "", *, client_id: str = "") -> str:
    """Infer device type from stable model tokens and friendly-name hints."""
    combined = f"{name} {model} {client_id}".lower()
    model_token = model.upper()
    if model_token in _EXACT_MODEL_TYPES:
        return _EXACT_MODEL_TYPES[model_token]
    if model_token.startswith("VSCTL") or "growhub" in combined or "controller" in combined:
        return "controller"
    if model_token.startswith("VSDRY") or "aerodrain" in combined or "dehumidifier" in combined:
        return "dehumidifier"
    if model_token.startswith(("VSHMD", "VSHUM")) or "aerostream" in combined or "humidifier" in combined:
        return "humidifier"
    if model_token.startswith("VSHT") or "aeroflux" in combined or "heater" in combined:
        return "heater"
    if "growcam" in combined or "camera" in combined:
        return "camera"
    if model_token.startswith("VSCB") or "vcure" in combined:
        return "curing_box"
    return "unknown"


def model_from_client_id(client_id: str) -> str:
    parts = client_id.split("-")
    candidate = parts[1] if len(parts) >= 2 else client_id
    return candidate if re.fullmatch(r"VS[A-Z]+[0-9][A-Z0-9]*", candidate, re.IGNORECASE) else ""
