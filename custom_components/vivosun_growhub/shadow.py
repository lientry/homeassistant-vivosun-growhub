"""Shadow and channel payload parsing plus desired-state payload builders."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict, cast

from .const import (
    CFAN_LEVEL_MAP,
    CFAN_NATURAL_WIND_VALUE,
    CHANNEL_MSG_FIRMWARE,
    DFAN_LEVEL_MAP,
    H09_MODE_AUTO,
    H09_MODE_MANUAL,
    LIGHT_MIN_BRIGHTNESS,
    SENSOR_UNAVAILABLE_SENTINEL,
    SHADOW_KEY_AIRCON,
    SHADOW_KEY_AUTO,
    SHADOW_KEY_CIRCULATOR_FAN,
    SHADOW_KEY_CONNECTED,
    SHADOW_KEY_DEHUMIDIFIER,
    SHADOW_KEY_DUCT_FAN,
    SHADOW_KEY_HEATER,
    SHADOW_KEY_HUMIDIFIER,
    SHADOW_KEY_LEVEL,
    SHADOW_KEY_LIGHT,
    SHADOW_KEY_MANU,
    SHADOW_KEY_MODE,
    SHADOW_KEY_OSC,
    SHADOW_KEY_PLAN,
    SHADOW_ROOT_REPORTED,
    SHADOW_ROOT_STATE,
    TOPIC_CHANNEL_APP,
)
from .ports import PHYSICAL_PORTS
from .reports import SparseReports
from .vseed import SeedReports

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .mqtt_client import ReceivedPublish

_SUPPORTED_REPORTED_ROOT_KEYS: frozenset[str] = frozenset(
    {
        "light",
        "cFan",
        "dFan",
        "hmdf",
        "dhmdf",
        "heat",
        "aircd",
        "plan",
        "cali",
        "btDev",
        "snsExt",
        "connected",
        "netVer",
        "tZone",
        "location",
        "tUnit",
        "ctrlTyp",
        "keyBuz",
        "lcdBl",
        "blTime",
        "portMod",
        "openApi",
        "ctlGlass",
        "ctlLight",
        "ctlLock",
        "cure",
        "seed",
    }
)
_DFAN_AUTO_FIELDS: frozenset[str] = frozenset(
    {
        "lvMin",
        "lvMax",
        "tMax",
        "tMin",
        "hMax",
        "hMin",
        "vpdMax",
        "vpdMin",
        "tStep",
        "hStep",
        "vpdStep",
        "exChk",
    }
)


class ShadowParseError(ValueError):
    """Raised when inbound shadow/channel payloads cannot be parsed."""


@dataclass(slots=True)
class ReportedFields:
    _snapshot: int = -1
    _fields: dict[str, tuple[int, object]] = field(default_factory=dict)

    def disconnect(self, shadow_version: int) -> None:
        self._snapshot = max(self._snapshot, shadow_version)
        self._fields.clear()

    def apply(self, version: int, values: Mapping[str, object], *, full: bool) -> dict[str, object]:
        if full and version >= self._snapshot:
            self._snapshot = version
            self._fields = {key: item for key, item in self._fields.items() if item[0] > version}
        if version > self._snapshot or (full and version == self._snapshot):
            for key, value in values.items():
                previous = self._fields.get(key)
                if previous is not None and previous[0] >= version:
                    continue
                self._fields[key] = (version, value)
        return {key: value for key, (_, value) in self._fields.items()}


class LightState(TypedDict, total=False):
    """Normalized light state slice from shadow.reported."""

    mode: int | None
    level: int | None
    manual_level: int | None
    spectrum: int | None
    in_plan: bool
    cycle: CycleState | None


class CycleState(TypedDict, total=False):
    """Sparse stored Cycle settings, in original firmware units."""

    onDur: int | None
    offDur: int | None
    lv: int | None
    lvOn: int | None
    lvOff: int | None
    spec: int | None
    rate: int | None


class CirculatorFanState(TypedDict, total=False):
    """Normalized circulator fan state slice from shadow.reported."""

    mode: int | None
    level: int | None
    manual_level: int | None
    oscillating: bool
    cycle: CycleState | None


class DuctFanAutoState(TypedDict, total=False):
    """Normalized dFan auto block from shadow.reported.dFan.auto."""

    lvMin: int | None
    lvMax: int | None
    tMax: int | None
    tMin: int | None
    hMax: int | None
    hMin: int | None
    vpdMax: int | None
    vpdMin: int | None
    tStep: int | None
    hStep: int | None
    vpdStep: int | None
    exChk: int | None


class DuctFanState(TypedDict, total=False):
    """Normalized duct fan state slice from shadow.reported."""

    mode: int | None
    level: int | None
    manual_level: int | None
    auto: DuctFanAutoState
    cycle: CycleState | None


class HumidifierState(TypedDict, total=False):
    """Normalized humidifier state slice from shadow.reported."""

    on: bool
    level: int | None
    manual_level: int | None
    in_plan: int | None
    vpd: int | None
    target_vpd: int | None
    mode: int | None
    water_warning: bool
    target_humidity: int | None



class DehumidifierState(TypedDict, total=False):
    """Normalized dehumidifier state slice from shadow.reported."""

    on: bool
    mode: int | None
    state: int | None
    pause: int | None
    target_humidity: int | None


class HeaterState(TypedDict, total=False):
    """Normalized heater state slice from shadow.reported."""

    on: bool
    level: int | None
    mode: int | None
    state: int | None
    target_temp: int | None
    vpd: int | None
    target_vpd: int | None
    min_temp: int | None
    max_temp: int | None
    in_plan: int | None


class AirConditionerState(TypedDict, total=False):
    """Reported aircd fields from the AeroLush C08."""

    state: int | None
    pause: int | None
    func: int | None
    wind_level: int | None
    target_temp: int | None
    min_target_temp: int | None
    target_humidity: int | None


class ConnectionState(TypedDict):
    """Normalized root connectivity state from shadow.reported."""

    connected: bool


class PlanStageEntry(TypedDict):
    """A single stage entry from the shadow plan."""

    stage_id: str
    start_time: int


class PlanState(TypedDict):
    """Normalized plan state from shadow.reported.plan."""

    active_stage: str | None
    stages: dict[str, PlanStageEntry]


class ShadowV1State(TypedDict, total=False):
    """HA-oriented shadow slice plus normalized metadata for diagnostics."""

    light: LightState
    cFan: CirculatorFanState
    dFan: DuctFanState
    hmdf: HumidifierState
    dhmdf: DehumidifierState
    heat: HeaterState
    aircd: AirConditionerState
    connection: ConnectionState
    plan: PlanState
    ports: dict[str, dict[str, object]]
    reported_supported: dict[str, object]


_READOUT_FIELDS = {
    "light": ("spectrum", "in_plan"),
    "cFan": ("oscillating",),
    "dFan": ("auto",),
}
_RAW_SETTINGS = frozenset({"plan", "cure", "ctlGlass", "ctlLight", "ctlLock"})
_WIRE_KEYS = {
    "manual_level": "manu.lv", "in_plan": "inPlan", "oscillating": "osc",
    "water_warning": "waterWarn", "target_vpd": "auto.tVpd", "vpd": "auto.vpdSwit",
    "min_target_temp": "tMin", "wind_level": "wdLv",
}


def _source_path(channel: str, key: str, raw: dict[str, object]) -> str:
    if key in ("level", "spectrum"):
        leaf = "lv" if key == "level" else "spec"
        if _as_int(raw.get(leaf)) is None and leaf in _mapping(raw.get("manu")):
            return f"manu.{leaf}"
        return leaf
    if key == "target_temp":
        return "tTemp" if channel == "aircd" else "targetTemp"
    if key == "target_humidity":
        if channel == "aircd":
            return "tHumi"
        nested = _mapping(raw.get("auto"))
        if channel == "hmdf" and ("tHumi" not in nested or _humidity_target(raw) is not None):
            return "targetHumi"
        return "auto.tHumi"
    if key == "on" and channel == "dhmdf":
        return "pause"
    return _WIRE_KEYS.get(key, key)


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


@dataclass(slots=True)
class ShadowReports:
    raw: SparseReports = field(default_factory=SparseReports)
    seed: SeedReports = field(default_factory=SeedReports)
    ports: SparseReports = field(default_factory=SparseReports)
    channels: dict[str, SparseReports] = field(default_factory=dict)

    def invalidate(self, channel: str, version: int | None) -> None:
        self.channels.setdefault(channel, SparseReports()).invalidate(version)

    def reconcile(
        self, target: dict[str, object], parsed: ShadowV1State, reported: dict[str, object] | None,
        body: object, topic: str, *, ordered_control: str | None, ordered_ports: bool, ordered_connection: bool,
    ) -> object:
        version = _mapping(body).get("version")
        version = version if type(version) is int and version >= 0 else None
        metadata = _mapping(_mapping(body).get("metadata"))
        meta = _mapping(metadata.get("reported"))
        changes = cast("dict[str, object]", parsed)
        supported = parsed.get("reported_supported", {})
        settings = {key: supported.pop(key) for key in _RAW_SETTINGS.intersection(supported)}
        raw = _mapping(target.setdefault("reported_supported", {}))
        plan = None
        if settings:
            changes.pop("plan", None)
            if reported is not None:
                merged = self.raw.apply(settings, meta, version, topic)
                for key in settings:
                    raw.pop(key, None)
                raw.update(merged)
                if "plan" in settings:
                    plan = _mapping(merged.get("plan"))
                    target["plan"] = _parse_plan_state(plan)
        if "seed" in supported:
            seed = supported.pop("seed")
            if reported is not None:
                raw["seed"] = self.seed.apply(seed, meta.get("seed"), version, topic)
        if not ordered_ports and reported is not None:
            ports = {key: reported[key] for key in PHYSICAL_PORTS.intersection(reported)}
            if ports:
                changes.pop("ports", None)
                target["ports"] = self.ports.apply(ports, meta, version, topic)
        for channel in ("connection", "aircd", "dhmdf", "hmdf", "heat", *_READOUT_FIELDS):
            if channel == ordered_control or (channel == "connection" and ordered_connection):
                continue
            fields = _mapping(changes.get(channel))
            selected = _READOUT_FIELDS.get(channel, tuple(fields))
            patch = {key: fields.pop(key) for key in selected if key in fields}
            if reported is None:
                if channel not in self.channels and channel != "connection":
                    fields.update(patch)
                continue
            if not patch:
                continue
            stamps = {}
            for key in patch:
                path = _source_path(channel, key, _mapping(reported.get(channel)))
                leaf: object = meta if channel == "connection" else meta.get(channel)
                for part in path.split("."):
                    leaf = _mapping(leaf).get(part)
                stamps[key] = leaf
            reports = self.channels.setdefault(channel, SparseReports())
            values = reports.apply(patch, stamps, version, topic)
            if not reports.updated:
                continue
            previous = _mapping(target.setdefault(channel, {}))
            for key in patch:
                previous.pop(key, None)
            previous.update(values)
        return plan


class ChannelSensorState(TypedDict, total=False):
    """Normalized channel/app sensor values for v1 sensor entities."""

    inTemp: int | None
    inHumi: int | None
    inVpd: int | None
    outTemp: int | None
    outHumi: int | None
    outVpd: int | None
    bTemp: int | None
    bHumi: int | None
    bVpd: int | None
    pTemp: int | None
    pHumi: int | None
    pVpd: int | None
    waterLv: int | None
    coreTemp: int | None
    rssi: int | None


def parse_shadow_document(document: dict[str, object], *, heater_uses_state_power: bool = False) -> ShadowV1State:
    """Parse a full shadow payload (`get/accepted` or `update/documents`)."""
    reported = _extract_reported(document)
    return parse_reported_fragment(reported, heater_uses_state_power=heater_uses_state_power)


def extract_shadow_reported(document: dict[str, object]) -> dict[str, object] | None:
    """Return genuine reported state, excluding desired-only cloud acknowledgements."""
    state = _as_dict(document.get(SHADOW_ROOT_STATE))
    if state is not None:
        reported = _as_dict(state.get(SHADOW_ROOT_REPORTED))
        if reported is not None:
            return reported
    current = _as_dict(document.get("current"))
    if current is not None:
        current_state = _as_dict(current.get(SHADOW_ROOT_STATE))
        if current_state is not None:
            return _as_dict(current_state.get(SHADOW_ROOT_REPORTED))
    return None


def reported_light_level_timestamp(document: dict[str, object]) -> int | None:
    """Return AWS metadata for the reported leaf used by light.level normalization."""
    current = _as_dict(document.get("current"))
    body = current if current is not None else document
    reported = extract_shadow_reported(body)
    light = _as_dict(reported.get("light")) if reported is not None else None
    if light is None:
        return None
    manual = _as_dict(light.get(SHADOW_KEY_MANU))
    path: tuple[str, ...]
    if SHADOW_KEY_LEVEL in light and (
        _as_int(light[SHADOW_KEY_LEVEL]) is not None
        or manual is None
        or SHADOW_KEY_LEVEL not in manual
    ):
        path = (SHADOW_KEY_LEVEL,)
    elif manual is not None and SHADOW_KEY_LEVEL in manual:
        path = (SHADOW_KEY_MANU, SHADOW_KEY_LEVEL)
    else:
        return None
    metadata = _as_dict(body.get("metadata"))
    reported_meta = _as_dict(metadata.get("reported")) if metadata is not None else None
    light_meta = _as_dict(reported_meta.get("light")) if reported_meta is not None else None
    leaf = light_meta
    for key in path:
        leaf = _as_dict(leaf.get(key)) if leaf is not None else None
    value = leaf.get("timestamp") if leaf is not None else None
    return value if type(value) is int and value >= 0 else None


def accepted_desired_light_level_timestamp(document: dict[str, object]) -> int | None:
    """Return cloud acceptance time for our desired manual light level."""
    metadata = _as_dict(document.get("metadata"))
    desired = _as_dict(metadata.get("desired")) if metadata is not None else None
    light = _as_dict(desired.get("light")) if desired is not None else None
    manual = _as_dict(light.get(SHADOW_KEY_MANU)) if light is not None else None
    leaf = _as_dict(manual.get(SHADOW_KEY_LEVEL)) if manual is not None else None
    timestamp = leaf.get("timestamp") if leaf is not None else None
    if type(timestamp) is int and timestamp >= 0:
        return timestamp
    response_timestamp = document.get("timestamp")
    return response_timestamp if type(response_timestamp) is int and response_timestamp >= 0 else None


def parse_reported_fragment(
    reported_fragment: dict[str, object], *, heater_uses_state_power: bool = False,
) -> ShadowV1State:
    """Parse partial/full reported-like fragments into normalized v1 state."""
    parsed: ShadowV1State = {
        "reported_supported": {
            key: value for key, value in reported_fragment.items() if key in _SUPPORTED_REPORTED_ROOT_KEYS
        }
    }
    port_reports = {
        key: value
        for key, value in reported_fragment.items()
        if key in ("usb1", "usb2", "plug1", "plug2") and isinstance(value, dict)
    }
    if port_reports:
        parsed["ports"] = cast("dict[str, dict[str, object]]", port_reports)

    light_raw = _as_dict(reported_fragment.get(SHADOW_KEY_LIGHT))
    if light_raw is not None:
        parsed["light"] = _parse_light_state(light_raw)

    cfan_raw = _as_dict(reported_fragment.get(SHADOW_KEY_CIRCULATOR_FAN))
    if cfan_raw is not None:
        parsed["cFan"] = _parse_cfan_state(cfan_raw)

    dfan_raw = _as_dict(reported_fragment.get(SHADOW_KEY_DUCT_FAN))
    if dfan_raw is not None:
        parsed["dFan"] = _parse_dfan_state(dfan_raw)

    hmdf_raw = _as_dict(reported_fragment.get(SHADOW_KEY_HUMIDIFIER))
    if hmdf_raw is not None:
        parsed["hmdf"] = _parse_hmdf_state(hmdf_raw)

    dhmdf_raw = _as_dict(reported_fragment.get(SHADOW_KEY_DEHUMIDIFIER))
    if dhmdf_raw is not None:
        parsed["dhmdf"] = _parse_dhmdf_state(dhmdf_raw)

    heat_raw = _as_dict(reported_fragment.get(SHADOW_KEY_HEATER))
    if heat_raw is not None:
        parsed["heat"] = _parse_heat_state(heat_raw, uses_state_power=heater_uses_state_power)

    aircd_raw = _as_dict(reported_fragment.get(SHADOW_KEY_AIRCON))
    if aircd_raw is not None:
        parsed["aircd"] = _parse_aircd_state(aircd_raw)

    if SHADOW_KEY_CONNECTED in reported_fragment:
        parsed["connection"] = ConnectionState(connected=_as_bool(reported_fragment.get(SHADOW_KEY_CONNECTED)))

    plan_raw = _as_dict(reported_fragment.get(SHADOW_KEY_PLAN))
    if plan_raw is not None:
        parsed["plan"] = _parse_plan_state(plan_raw)

    return parsed


def parse_shadow_delta_payload(
    delta_payload: dict[str, object], *, heater_uses_state_power: bool = False,
) -> ShadowV1State:
    """Parse update delta payloads where fields are under the root `state` key."""
    state = _as_dict(delta_payload.get(SHADOW_ROOT_STATE))
    if state is None:
        return {}
    return parse_reported_fragment(state, heater_uses_state_power=heater_uses_state_power)


def parse_channel_sensor_payload(payload: bytes) -> ChannelSensorState:
    """Parse channel/app payload bytes and return supported sensor keys only."""
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as err:
        raise ShadowParseError("Channel payload contains invalid JSON") from err
    if not isinstance(decoded, dict):
        raise ShadowParseError("Channel payload root must be an object")
    return _parse_channel_sensor_object(decoded)


def parse_channel_publish(message: ReceivedPublish, *, topic_prefix: str) -> ChannelSensorState | None:
    """Parse a channel/app publish when topic matches the expected topic prefix."""
    expected_topic = TOPIC_CHANNEL_APP.format(topic_prefix=topic_prefix)
    if message.topic != expected_topic:
        return None
    return parse_channel_sensor_payload(message.payload)


def build_firmware_install_payload(version: str, url: str) -> dict[str, object]:
    """Build the channel/app command that makes a device download and flash the image at `url`."""
    return {"msgId": 0, "msgType": CHANNEL_MSG_FIRMWARE, "data": {"ver": version, "url": url}}


def parse_firmware_progress(payload: bytes) -> int | None:
    """Return `prog` from a channel/dev firmware report: 0-100, or a negative device error code."""
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError as err:
        raise ShadowParseError("Firmware progress contains invalid JSON") from err
    if not isinstance(decoded, dict) or decoded.get("msgType") != CHANNEL_MSG_FIRMWARE:
        return None
    data = decoded.get("data")
    progress = data.get("prog") if isinstance(data, dict) else None
    return progress if type(progress) is int and progress <= 100 else None


def build_light_level_payload(level: int) -> dict[str, object]:
    """Build desired light level payload for `desired.light.manu.lv`."""
    return _build_level_payload(SHADOW_KEY_LIGHT, clamp_light_level(level))


def build_cfan_level_payload(level: int) -> dict[str, object]:
    """Build desired cFan level payload for `desired.cFan.manu.lv`."""
    if level < 0 or (level > 100 and level != CFAN_NATURAL_WIND_VALUE):
        raise ValueError(f"cFan level must be in range 0..100 or {CFAN_NATURAL_WIND_VALUE}")
    return _build_desired_payload(
        SHADOW_KEY_CIRCULATOR_FAN,
        {SHADOW_KEY_MODE: 0, SHADOW_KEY_MANU: {SHADOW_KEY_LEVEL: level}},
    )


def build_dfan_level_payload(level: int) -> dict[str, object]:
    """Build desired dFan level payload for `desired.dFan.manu.lv`."""
    return _build_level_payload(SHADOW_KEY_DUCT_FAN, level)


def clamp_light_level(level: int) -> int:
    """Clamp light brightness to device-supported range."""
    if level <= 0:
        return 0
    return max(LIGHT_MIN_BRIGHTNESS, min(100, level))


def cfan_percentage_to_shadow(percentage: int) -> int:
    """Convert HA percentage (0-100) to cFan shadow level."""
    level = _percentage_to_app_level(percentage)
    return CFAN_LEVEL_MAP[level]


def dfan_percentage_to_shadow(percentage: int) -> int:
    """Convert HA percentage (0-100) to dFan shadow level."""
    level = _percentage_to_app_level(percentage)
    return DFAN_LEVEL_MAP[level]


def cfan_shadow_to_percentage(shadow_level: int | None) -> int | None:
    """Convert cFan shadow level to HA percentage."""
    if shadow_level is None:
        return None
    if shadow_level == CFAN_NATURAL_WIND_VALUE:
        return None
    return _shadow_level_to_percentage(shadow_level, CFAN_LEVEL_MAP)


def dfan_shadow_to_percentage(shadow_level: int | None) -> int | None:
    """Convert dFan shadow level to HA percentage."""
    if shadow_level is None:
        return None
    return _shadow_level_to_percentage(shadow_level, DFAN_LEVEL_MAP)


def build_light_mode_payload(mode: int) -> dict[str, object]:
    """Build desired light mode payload for `desired.light.mode`."""
    return _build_desired_payload(SHADOW_KEY_LIGHT, {SHADOW_KEY_MODE: mode})


def build_light_spectrum_payload(spectrum: int, *, cycle: bool = False) -> dict[str, object]:
    return _build_desired_payload(SHADOW_KEY_LIGHT, {"cycle" if cycle else SHADOW_KEY_MANU: {"spec": spectrum}})


def build_cfan_oscillate_payload(enabled: bool) -> dict[str, object]:
    """Build desired oscillation payload for `desired.cFan.osc`."""
    return _build_desired_payload(SHADOW_KEY_CIRCULATOR_FAN, {SHADOW_KEY_OSC: int(enabled)})


def build_dfan_auto_threshold_payload(field: str, value: int | None) -> dict[str, object]:
    """Build desired dFan auto-threshold payload for `desired.dFan.auto.<field>`."""
    if field not in _DFAN_AUTO_FIELDS:
        raise ValueError(f"Unsupported dFan auto field: {field}")
    normalized_value = SENSOR_UNAVAILABLE_SENTINEL if value is None else value
    return _build_desired_payload(SHADOW_KEY_DUCT_FAN, {SHADOW_KEY_AUTO: {field: normalized_value}})


def build_hmdf_on_payload(on: bool) -> dict[str, object]:
    """Build desired humidifier on/off payload."""
    return _build_desired_payload(SHADOW_KEY_HUMIDIFIER, {"on": int(on)})


def build_hmdf_level_payload(level: int) -> dict[str, object]:
    """Build desired humidifier manual level payload."""
    if level < 0 or level > 10:
        raise ValueError("Humidifier level must be in range 0..10")
    return _build_desired_payload(
        SHADOW_KEY_HUMIDIFIER,
        {SHADOW_KEY_MODE: 0, SHADOW_KEY_MANU: {SHADOW_KEY_LEVEL: level}},
    )


def build_hmdf_mode_payload(mode: int) -> dict[str, object]:
    """Build desired humidifier mode payload (0=manual, 1=auto)."""
    return _build_desired_payload(SHADOW_KEY_HUMIDIFIER, {SHADOW_KEY_MODE: mode})


def build_hmdf_target_payload(target_humidity: int) -> dict[str, object]:
    """Build desired humidifier auto target humidity (raw, scaled by 100)."""
    return _build_desired_payload(SHADOW_KEY_HUMIDIFIER, {"targetHumi": target_humidity})


def build_h09_manual_payload(level: int) -> dict[str, object]:
    """Set the H09 manual mist output, including zero to stop."""
    if not 0 <= level <= 100:
        raise ValueError("H09 manual mist level must be in range 0..100")
    return _build_desired_payload(
        SHADOW_KEY_HUMIDIFIER,
        {SHADOW_KEY_MODE: H09_MODE_MANUAL, SHADOW_KEY_MANU: {SHADOW_KEY_LEVEL: level}},
    )


def build_h09_auto_payload(target_humidity: int | None = None) -> dict[str, object]:
    """Engage H09 automatic humidity control, optionally setting its target."""
    hmdf: dict[str, object] = {SHADOW_KEY_MODE: H09_MODE_AUTO}
    if target_humidity is not None:
        hmdf[SHADOW_KEY_AUTO] = {"tHumi": target_humidity}
    return _build_desired_payload(SHADOW_KEY_HUMIDIFIER, hmdf)


def build_heat_on_payload(on: bool) -> dict[str, object]:
    """Build desired heater on/off payload."""
    return _build_desired_payload(SHADOW_KEY_HEATER, {"on": int(on)})


def build_heat_level_payload(level: int) -> dict[str, object]:
    """Build desired heater manual level payload."""
    if level < 0 or level > 10:
        raise ValueError("Heater level must be in range 0..10")
    return _build_desired_payload(
        SHADOW_KEY_HEATER,
        {SHADOW_KEY_MODE: 0, SHADOW_KEY_MANU: {SHADOW_KEY_LEVEL: level}},
    )


def build_heat_mode_payload(mode: int) -> dict[str, object]:
    """Build desired heater mode payload (0=manual, 1=auto)."""
    return _build_desired_payload(SHADOW_KEY_HEATER, {SHADOW_KEY_MODE: mode})


def build_heat_target_payload(target_temp: int) -> dict[str, object]:
    """Build desired heater auto target temperature (raw, scaled by 100)."""
    return _build_desired_payload(SHADOW_KEY_HEATER, {"targetTemp": target_temp})


def build_heat_state_payload(on: bool) -> dict[str, object]:
    """Set power on heaters that report it as ``state`` (e.g. AeroFlux VSHTW72)."""
    return _build_desired_payload(SHADOW_KEY_HEATER, {"state": int(on)})


def build_heat_ttemp_payload(target_temp: int) -> dict[str, object]:
    """Set the target on heaters that report it as ``tTemp`` (centi-degrees Celsius)."""
    return _build_desired_payload(SHADOW_KEY_HEATER, {"tTemp": target_temp})


def build_aircd_on_payload(on: bool) -> dict[str, object]:
    """Set the C08 power state."""
    return _build_desired_payload(SHADOW_KEY_AIRCON, {"state": int(on)})


def build_aircd_func_payload(func: int) -> dict[str, object]:
    """Turn the C08 on with a selected function."""
    return _build_desired_payload(SHADOW_KEY_AIRCON, {"state": 1, "func": func})


def build_aircd_target_temp_payload(target_temp: int) -> dict[str, object]:
    """Set the C08 target temperature in centi-degrees Celsius."""
    return _build_desired_payload(SHADOW_KEY_AIRCON, {"tTemp": target_temp})


def build_dhmdf_target_payload(target_humidity: int) -> dict[str, object]:
    """Build desired dehumidifier auto target humidity (raw, scaled by 100)."""
    return _build_desired_payload(SHADOW_KEY_DEHUMIDIFIER, {"auto": {"tHumi": target_humidity}})


def build_dhmdf_on_payload(on: bool) -> dict[str, object]:
    """Build desired dehumidifier pause payload (pause=0 means running)."""
    return _build_desired_payload(SHADOW_KEY_DEHUMIDIFIER, {"pause": 0 if on else 1})


def _extract_reported(document: dict[str, object]) -> dict[str, object]:
    reported = extract_shadow_reported(document)
    if reported is not None:
        return reported

    state = _as_dict(document.get(SHADOW_ROOT_STATE))

    if state is not None:
        desired = _as_dict(state.get("desired"))
        if desired is not None:
            # Preserve legacy desired-only startup state for other channels.
            return {key: {field: val for field, val in value.items() if field != "cycle"}
                    if key in ("light", "cFan") and isinstance(value, dict) else value
                    for key, value in desired.items()
                    if key not in ("dFan", "aircd", "seed", "usb1", "usb2", "plug1", "plug2")}

    raise ShadowParseError("Shadow payload does not include state.reported or state.desired")


def _parse_light_state(light: dict[str, object]) -> LightState:
    result: LightState = {}
    if SHADOW_KEY_MODE in light:
        result["mode"] = _as_int(light[SHADOW_KEY_MODE])
    manu = _as_dict(light.get(SHADOW_KEY_MANU))
    if manu is not None and SHADOW_KEY_LEVEL in manu:
        result["manual_level"] = _as_int(manu[SHADOW_KEY_LEVEL])
    if SHADOW_KEY_LEVEL in light:
        level = _as_int(light[SHADOW_KEY_LEVEL])
        result["level"] = level if level is not None else result.get("manual_level")
    elif "manual_level" in result:
        result["level"] = result["manual_level"]

    if "spec" in light or (manu is not None and "spec" in manu):
        spectrum = _as_int(light["spec"]) if "spec" in light else None
        if spectrum is None and manu is not None and "spec" in manu:
            spectrum = _as_int(manu["spec"])
        result["spectrum"] = _normalize_sentinel_int(spectrum)
    if "inPlan" in light:
        result["in_plan"] = _as_bool(light["inPlan"])
    if "cycle" in light:
        result["cycle"] = _parse_cycle(light)
    return result


def _parse_cfan_state(cfan: dict[str, object]) -> CirculatorFanState:
    result: CirculatorFanState = {}
    manu = _as_dict(cfan.get(SHADOW_KEY_MANU))
    if SHADOW_KEY_MODE in cfan:
        result["mode"] = _as_int(cfan[SHADOW_KEY_MODE])
    if manu is not None and SHADOW_KEY_LEVEL in manu:
        result["manual_level"] = _as_int(manu[SHADOW_KEY_LEVEL])
    if SHADOW_KEY_LEVEL in cfan:
        level = _as_int(cfan[SHADOW_KEY_LEVEL])
        result["level"] = level if level is not None else result.get("manual_level")
    elif "manual_level" in result:
        result["level"] = result["manual_level"]
    if SHADOW_KEY_OSC in cfan:
        result["oscillating"] = _as_bool(cfan[SHADOW_KEY_OSC])
    if "cycle" in cfan:
        result["cycle"] = _parse_cycle(cfan)
    return result


def _parse_dfan_state(dfan: dict[str, object]) -> DuctFanState:
    """Keep actual root output separate from the stored manual selection."""
    result: DuctFanState = {}
    if SHADOW_KEY_MODE in dfan:
        result["mode"] = _as_int(dfan[SHADOW_KEY_MODE])
    manu = _as_dict(dfan.get(SHADOW_KEY_MANU))
    if manu is not None and SHADOW_KEY_LEVEL in manu:
        result["manual_level"] = _as_int(manu[SHADOW_KEY_LEVEL])
    if SHADOW_KEY_LEVEL in dfan:
        result["level"] = _as_int(dfan[SHADOW_KEY_LEVEL])

    auto = _as_dict(dfan.get(SHADOW_KEY_AUTO))
    if auto is not None:
        result["auto"] = cast(
            "DuctFanAutoState",
            {
                field: _normalize_sentinel_int(_as_int(auto[field]))
                for field in _DFAN_AUTO_FIELDS
                if field in auto
            },
        )
    if "cycle" in dfan:
        result["cycle"] = _parse_cycle(dfan)
    return result


def _parse_cycle(channel: dict[str, object]) -> CycleState | None:
    """Retain sparse targets; explicit invalid blocks and leaves clear prior values."""
    cycle = _as_dict(channel.get("cycle"))
    if cycle is None:
        return None
    return cast("CycleState", {
        key: _normalize_sentinel_int(_as_int(value))
        for key, value in cycle.items()
        if key in ("onDur", "offDur", "lv", "lvOn", "lvOff", "spec", "rate")
    })


def _humidity_target(hmdf: dict[str, object]) -> int | None:
    return _normalize_sentinel_int(_as_int(hmdf.get("targetHumi")))


def _parse_hmdf_state(hmdf: dict[str, object]) -> HumidifierState:
    manu = _as_dict(hmdf.get(SHADOW_KEY_MANU))
    manual_level = _as_int(manu.get(SHADOW_KEY_LEVEL)) if manu is not None else None
    level = _as_int(hmdf.get(SHADOW_KEY_LEVEL))
    if level is None:
        level = manual_level

    result: HumidifierState = {}
    if "inPlan" in hmdf:
        result["in_plan"] = _as_int(hmdf["inPlan"])
    if "manu" in hmdf and (manu is None or SHADOW_KEY_LEVEL in manu):
        result["manual_level"] = manual_level
    if "on" in hmdf:
        result["on"] = _as_bool(hmdf["on"])
    if SHADOW_KEY_LEVEL in hmdf or manual_level is not None:
        result["level"] = level
    if SHADOW_KEY_MODE in hmdf:
        result["mode"] = _as_int(hmdf[SHADOW_KEY_MODE])
    if "waterWarn" in hmdf:
        result["water_warning"] = _as_bool(hmdf["waterWarn"])

    if "targetHumi" in hmdf:
        result["target_humidity"] = _humidity_target(hmdf)
    auto = _as_dict(hmdf.get(SHADOW_KEY_AUTO))
    if "auto" in hmdf and (auto is None or "vpdSwit" in auto):
        result["vpd"] = _as_int(auto.get("vpdSwit")) if auto is not None else None
    if "auto" in hmdf and (auto is None or "tVpd" in auto):
        result["target_vpd"] = _as_int(auto.get("tVpd")) if auto is not None else None
    if auto is not None and "tHumi" in auto:
        nested_target = _normalize_sentinel_int(_as_int(auto["tHumi"]))
        if result.get("target_humidity") is None:
            result["target_humidity"] = nested_target
    return result



def _parse_dhmdf_state(dhmdf: dict[str, object]) -> DehumidifierState:
    # Build a sparse result so that partial update/accepted messages (e.g. only
    # containing "pause") don't clobber unrelated fields via _deep_merge_mapping.
    result: DehumidifierState = {}
    auto = _as_dict(dhmdf.get("auto")) or {}
    if "tHumi" in auto:
        raw_humi = _normalize_sentinel_int(_as_int(auto.get("tHumi")))
        if raw_humi is not None:
            result["target_humidity"] = raw_humi
    mode = _as_int(dhmdf.get("mode")) if "mode" in dhmdf else None
    pause = _as_int(dhmdf.get("pause")) if "pause" in dhmdf else None
    if mode is not None:
        result["mode"] = mode
    if pause is not None:
        result["pause"] = pause
    if "state" in dhmdf:
        result["state"] = _as_int(dhmdf.get("state"))
    # AeroDrain D12: mode=0 means auto-dehumidify (normal run state).
    # Use only pause to determine on/off — pause=0 means running.
    if "pause" in dhmdf:
        result["on"] = pause == 0
    return result


def _parse_heat_state(heat: dict[str, object], *, uses_state_power: bool) -> HeaterState:
    result: HeaterState = {}
    manu = _as_dict(heat.get(SHADOW_KEY_MANU))
    manual_level = _as_int(manu.get(SHADOW_KEY_LEVEL)) if manu is not None else None
    if "on" in heat:
        result["on"] = _as_bool(heat["on"])
    if SHADOW_KEY_LEVEL in heat:
        level = _as_int(heat[SHADOW_KEY_LEVEL])
        result["level"] = level if level is not None else manual_level
    elif manu is not None and SHADOW_KEY_LEVEL in manu:
        result["level"] = manual_level
    if SHADOW_KEY_MODE in heat:
        result["mode"] = _as_int(heat[SHADOW_KEY_MODE])
    if "state" in heat:
        result["state"] = _as_int(heat["state"])
    target_key = "tTemp" if uses_state_power else "targetTemp"
    if target_key in heat:
        result["target_temp"] = _normalize_sentinel_int(_as_int(heat[target_key]))
    if uses_state_power:
        if "vpdSwit" in heat:
            result["vpd"] = _as_int(heat["vpdSwit"])
        if "inPlan" in heat:
            result["in_plan"] = _as_int(heat["inPlan"])
        if "tVpd" in heat:
            result["target_vpd"] = _as_int(heat["tVpd"])
        if "minTemp" in heat:
            result["min_temp"] = _normalize_sentinel_int(_as_int(heat["minTemp"]))
        if "maxTemp" in heat:
            result["max_temp"] = _normalize_sentinel_int(_as_int(heat["maxTemp"]))
    return result


def _parse_aircd_state(aircd: dict[str, object]) -> AirConditionerState:
    """Only emit fields present in a reported fragment."""
    keys = {
        "state": "state",
        "pause": "pause",
        "func": "func",
        "wdLv": "wind_level",
        "tTemp": "target_temp",
        "tMin": "min_target_temp",
        "tHumi": "target_humidity",
    }
    return cast(
        "AirConditionerState",
        {
            target: _normalize_sentinel_int(_as_int(aircd[source]))
            for source, target in keys.items()
            if source in aircd
        },
    )


def _parse_plan_state(plan: dict[str, object]) -> PlanState:
    stages: dict[str, PlanStageEntry] = {}
    active_stage: str | None = None
    latest_start_t = 0

    for key in ("stage1", "stage2", "stage3", "stage4"):
        stage_raw = _as_dict(plan.get(key))
        if stage_raw is None:
            continue
        cont_id = stage_raw.get("contId", "")
        start_t = _as_int(stage_raw.get("startT")) or 0
        stage_id = str(cont_id).split("+")[0] if cont_id else ""
        stages[key] = PlanStageEntry(stage_id=stage_id, start_time=start_t)
        if start_t > latest_start_t:
            latest_start_t = start_t
            active_stage = key

    return PlanState(active_stage=active_stage, stages=stages)



_LIVE_CLOCK_SKEW_SECONDS = 5


def parse_data_log(document: dict[str, object], device_id: str, now: int) -> tuple[int, ChannelSensorState] | None:
    stamp = document.get("timestamp")
    values = document.get("param")
    if (document.get("deviceId") != device_id or type(stamp) is not int
            or not now - 180 <= stamp <= now + _LIVE_CLOCK_SKEW_SECONDS
            or type(document.get("reportType")) is not int or document["reportType"] != 0
            or not isinstance(values, dict)):
        return None
    return stamp, _parse_channel_sensor_object(values)


def _parse_channel_sensor_object(payload: dict[str, object]) -> ChannelSensorState:
    sensors: ChannelSensorState = {}
    sensor_values = cast("dict[str, int | None]", sensors)

    for key in (
        "inTemp", "inHumi", "inVpd",
        "outTemp", "outHumi", "outVpd",
        "bTemp", "bHumi", "bVpd",
        "pTemp", "pHumi", "pVpd",
        "waterLv", "coreTemp", "rssi",
    ):
        if key in payload:
            sensor_values[key] = _normalize_sentinel_int(_as_int(payload.get(key)))

    return sensors


def _build_level_payload(key: str, level: int) -> dict[str, object]:
    if level < 0 or level > 100:
        raise ValueError("Level must be in range 0..100")
    return _build_desired_payload(key, {SHADOW_KEY_MODE: 0, SHADOW_KEY_MANU: {SHADOW_KEY_LEVEL: level}})


def _build_desired_payload(key: str, value: dict[str, object]) -> dict[str, object]:
    return {"state": {"desired": {key: value}}}


def _as_dict(value: object) -> dict[str, object] | None:
    return value if isinstance(value, dict) else None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    return False


def _normalize_sentinel_int(value: int | None) -> int | None:
    if value == SENSOR_UNAVAILABLE_SENTINEL:
        return None
    return value


def _percentage_to_app_level(percentage: int) -> int:
    if percentage <= 0:
        return 0
    return max(1, min(10, round(percentage / 10)))


def _shadow_level_to_percentage(shadow_level: int, level_map: tuple[int, ...]) -> int:
    if shadow_level <= 0:
        return 0

    best_level = 1
    best_diff = abs(level_map[1] - shadow_level)
    for level in range(2, len(level_map)):
        diff = abs(level_map[level] - shadow_level)
        if diff < best_diff:
            best_diff = diff
            best_level = level
    return best_level * 10
