from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from homeassistant.exceptions import ServiceValidationError

from .const import SENSOR_UNAVAILABLE_SENTINEL
from .devices import MODEL_X42

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import VivosunCoordinator
    from .models import DeviceInfo

Path = tuple[str, ...]
Accessory = Literal["heat", "hmdf"]
AI_POLICY = {"Standard": 0, "Eco": 1, "Performance": 2}
PRODUCTS: dict[Accessory, int] = {"heat": 23, "hmdf": 18}
MISSING = object()


@dataclass(frozen=True)
class Setting:
    key: str
    name: str
    low: int
    high: int
    step: int
    scale: int = 1
    unit: str | None = None

    def encode(self, value: float) -> int:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not self.low / self.scale <= value <= self.high / self.scale):
            raise ServiceValidationError("Invalid X42 setting")
        scaled = value * self.scale
        raw = round(scaled)
        if (abs(scaled - raw) > 1e-6 or not self.low <= raw <= self.high
                or (raw - self.low) % self.step):
            raise ServiceValidationError("X42 setting is outside its supported range or precision")
        return raw

    def decode(self, value: int | None) -> float | None:
        if value is None or not self.low <= value <= self.high:
            return None
        return value / self.scale


AI_SETTINGS = {
    "tarTD": Setting("ai_target_temperature_day", "AI Target Temperature Day", 1000, 3500, 50, 100, "°C"),
    "tarTN": Setting("ai_target_temperature_night", "AI Target Temperature Night", 1000, 3500, 50, 100, "°C"),
    "tarHD": Setting("ai_target_humidity_day", "AI Target Humidity Day", 2000, 9500, 100, 100, "%"),
    "tarHN": Setting("ai_target_humidity_night", "AI Target Humidity Night", 2000, 9500, 100, 100, "%"),
    "lgtLv": Setting("ai_light_brightness", "AI Light Brightness", 0, 100, 1, unit="%"),
    "lgtDur": Setting("ai_light_duration", "AI Light Duration", 0, 86400, 60, unit="s"),
    "lgtSun": Setting("ai_light_ramp", "AI Light Ramp", 0, 86400, 60, unit="s"),
}
AI_START = Setting("ai_light_start", "AI Light Start", 0, 86399, 1)
HUMIDITY_SETTINGS: dict[Path, Setting] = {
    ("hmdf", "auto", "tHumi"): Setting(
        "humidifier_target_humidity", "Humidifier Target Humidity", 0, 10000, 100, 100, "%",
    ),
    ("hmdf", "manu", "lv"): Setting("humidifier_mist_level", "Humidifier Manual Mist Level", 0, 100, 1, unit="%"),
}
WRITE_SETTINGS: dict[Path, Setting] = {
    **{("algo", "target", key): setting for key, setting in AI_SETTINGS.items()},
    ("algo", "target", "lgtTim"): AI_START,
    ("algo", "target", "policy"): Setting("ai_level", "AI Level", 0, 2, 1),
    ("heat", "state"): Setting("heater_power", "Heater Power", 0, 1, 1),
    ("heat", "tTemp"): Setting("heater_temperature", "Heater Temperature", 0, 4000, 100, 100, "°C"),
    **HUMIDITY_SETTINGS,
}
TEMPERATURE_PATHS = frozenset({
    *(path for path, setting in WRITE_SETTINGS.items() if setting.unit == "°C"),
    *(("heat", field) for field in ("minTemp", "maxTemp", "tStep")),
})
REPORT_PATHS: frozenset[Path] = frozenset({
    ("tUnit",), ("algo", "target", "tarVD"), ("algo", "target", "tarVN"),
    *WRITE_SETTINGS,
    *(("heat", key) for key in ("lv", "mode", "inPlan", "pause", "paStat", "lvMax", "tStep",
                                "vpdSwit", "tVpd", "minTemp", "maxTemp", "vpdStep", "timeStep")),
    *(("hmdf", key) for key in ("lv", "mode", "inPlan", "waterWarn", "paStat")),
    *(("hmdf", "auto", key) for key in ("lvOn", "tVpd", "maxHumi", "vpdSwit", "range")),
    *(("hmdf", "cycle", key) for key in ("lvOn", "lvOff", "tOffset", "onDur", "offDur")),
    *(("hmdf", "timer", key) for key in ("setTime", "lvOn", "startTime")),
})

ACCESSORY_SETTINGS: dict[Accessory, dict[str, tuple[Path, int]]] = {
    "heat": {
        "target_temperature": (("tTemp",), 100),
        "minimum_temperature": (("minTemp",), 100),
        "maximum_temperature": (("maxTemp",), 100),
        "temperature_step": (("tStep",), 100),
        "maximum_level": (("lvMax",), 1),
        "vpd_enabled_code": (("vpdSwit",), 1),
        "target_vpd": (("tVpd",), 100),
        "vpd_step": (("vpdStep",), 100),
        "time_step_seconds": (("timeStep",), 1),
        "pause_code": (("pause",), 1),
    },
    "hmdf": {
        "manual_level": (("manu", "lv"), 1),
        "target_humidity": (("auto", "tHumi"), 100),
        "maximum_humidity": (("auto", "maxHumi"), 100),
        "target_vpd": (("auto", "tVpd"), 100),
        "vpd_enabled_code": (("auto", "vpdSwit"), 1),
        "auto_level": (("auto", "lvOn"), 1),
        "cycle_on_level": (("cycle", "lvOn"), 1),
        "cycle_off_level": (("cycle", "lvOff"), 1),
        "cycle_start_seconds": (("cycle", "tOffset"), 1),
        "cycle_on_seconds": (("cycle", "onDur"), 1),
        "cycle_off_seconds": (("cycle", "offDur"), 1),
        "timer_seconds": (("timer", "setTime"), 1),
        "timer_level": (("timer", "lvOn"), 1),
        "timer_start_seconds": (("timer", "startTime"), 1),
        "water_warning_code": (("waterWarn",), 1),
    },
}


def accessory_attributes(coordinator: VivosunCoordinator, device_id: str, accessory: Accessory) -> dict[str, object]:
    if not coordinator.x42_paired(device_id, accessory):
        return {}
    attrs: dict[str, object] = {}
    celsius = coordinator.x42_value(device_id, ("tUnit",)) == 0
    fields = {
        **ACCESSORY_SETTINGS[accessory],
        "in_plan": (("inPlan",), 1),
        "pause_status": (("paStat",), 1),
    }
    for label, (path, scale) in fields.items():
        if "temperature" in label and not celsius:
            continue
        value = coordinator.x42_value(device_id, (accessory, *path))
        if value is not None:
            attrs[label] = value if scale == 1 else value / scale
    if (ai := coordinator.x42_ai_active(device_id)) is not None:
        attrs["ai_mode_active"] = ai
    return attrs


def field_value(raw: object, path: Path) -> object:
    for part in path:
        if not isinstance(raw, dict):
            return None
        if part not in raw:
            return MISSING
        raw = raw[part]
    return raw


def report_paths(reported: dict[str, object], known: Sequence[Path]) -> set[Path]:
    ports = {path[1] for path in known if path[0] == "ble"}
    ble = reported.get("ble")
    if isinstance(ble, dict):
        ports.update(port for port in ble if port.startswith("p") and port[1:].isascii() and port[1:].isdigit())
    return set(REPORT_PATHS) | {("ble", port, key) for port in ports for key in ("prod", "stat")}


def paired_port(values: Mapping[Path, int | None], accessory: Accessory) -> str | None:
    matches = [
        path[1] for path, value in values.items()
        if path[0] == "ble" and path[2] == "prod" and value == PRODUCTS[accessory]
        and values.get(("ble", path[1], "stat")) == 1
    ]
    return matches[0] if len(matches) == 1 else None


def reported_int(raw: object) -> int | None:
    return raw if type(raw) is int and raw != SENSOR_UNAVAILABLE_SENTINEL else None


def reported_connection(raw: object) -> bool | None:
    if type(raw) is bool:
        return raw
    if type(raw) is int and raw in (0, 1):
        return bool(raw)
    return None


def payload(path: Path, value: int) -> dict[str, object]:
    nested: object = value
    for part in reversed(path):
        nested = {part: nested}
    return {"state": {"desired": nested}}


def is_x42(device: DeviceInfo | None) -> bool:
    return device is not None and device.model_token == MODEL_X42 and device.mqtt_route is not None


def watch_accessory(
    entry: ConfigEntry, coordinator: VivosunCoordinator, add: AddEntitiesCallback,
    accessory: Accessory, factory: Callable[[str], Sequence[Entity]],
) -> None:
    seen: set[str] = set()
    subscribed = False

    def discover() -> None:
        for device in coordinator.devices:
            device_id = device.device_id
            if is_x42(device) and device_id not in seen and coordinator.x42_paired(device_id, accessory):
                add(list(factory(device_id)))
                seen.add(device_id)

    def inventory(devices: list[DeviceInfo]) -> None:
        nonlocal subscribed
        if not subscribed and any(is_x42(device) for device in devices):
            entry.async_on_unload(coordinator.async_add_listener(discover))
            subscribed = True
        if subscribed:
            discover()

    entry.async_on_unload(coordinator.async_add_discovery_listener(inventory, cameras=False))
