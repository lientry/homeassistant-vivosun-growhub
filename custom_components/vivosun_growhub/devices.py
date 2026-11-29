from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .const import (
    SENSOR_KEY_BOX_HUMI,
    SENSOR_KEY_BOX_TEMP,
    SENSOR_KEY_BOX_VPD,
    SENSOR_KEY_CORE_TEMP,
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
S04_LIGHT_MAX = 4096
S04_REPORTED_KEYS = frozenset({"pCo2", "pLgt"})
THB1_GROUP = 6
THB1_DIAGNOSTICS = frozenset({"bat", "brssi"})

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
    MODEL_THB1: _PROBE | _BUILTIN | THB1_DIAGNOSTICS,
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
_E42_CLIMATE = (
    ClimateSource("probe", "in", ("in", "p"), ("in", "p")),
    ClimateSource("built_in", "out", ("out", "b"), ("out", "b")),
)
_E42AP_CLIMATE = (
    ClimateSource("probe", "in", ("p", "in"), ("p", "in")),
    ClimateSource("built_in", "out", ("b", "out"), ("b", "out")),
)
_CLIMATE_SOURCES: dict[str, tuple[ClimateSource, ...]] = {
    MODEL_E42: _E42_CLIMATE,
    MODEL_E42A: _E42_CLIMATE,
    MODEL_E42AP: _E42AP_CLIMATE,
    MODEL_X42: _E42AP_CLIMATE,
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
    return _SENSORS_BY_MODEL.get(model_token, _SENSORS_BY_TYPE.get(device_type, frozenset()))
