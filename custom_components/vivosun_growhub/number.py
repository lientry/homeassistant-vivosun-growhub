"""Stored VSeed S40 growth-stage settings on Home Assistant number entities."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfTemperature, UnitOfTime
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import h05
from .const import DOMAIN
from .coordinator import VivosunCoordinator
from .devices import MODEL_A22, MODEL_H05
from .discovery import watch_devices
from .entity_helpers import build_device_info, is_entity_available, shadow_slice
from .ports import A22_PORTS
from .vseed import SETTING_LIMITS, STAGES, command, reported_seed
from .x42 import AI_SETTINGS, HUMIDITY_SETTINGS, is_x42, watch_accessory

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData
    from .x42 import Path, Setting

_SETTINGS: dict[str, tuple[str, int, str | None]] = {
    "tTemp": ("Root Temperature", 100, UnitOfTemperature.CELSIUS),
    "tHumi": ("Dome Humidity", 100, PERCENTAGE),
    "lgtLv": ("Light Intensity", 1, PERCENTAGE),
    "lgtOnDur": ("Light Duration", 1, "s"),
    "pumpDailyRuns": ("Irrigation Runs Per Day", 1, None),
}


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up native number controls for VSeed stages and A22 ports."""
    runtime = cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])
    if runtime.coordinator is None:
        return
    coordinator = runtime.coordinator
    def factory(device: VivosunDeviceInfo) -> list[NumberEntity]:
        if device.model_token == MODEL_H05 and device.device_type == "humidifier":
            return [VivosunH05MistLevel(coordinator, device.device_id)]
        if device.device_type == "vseed":
            return [VivosunSeedSettingNumber(coordinator, device.device_id, phase, key)
                    for phase in (1, 2, 3) for key in _SETTINGS]
        if device.model_token == MODEL_A22:
            return [VivosunA22Number(coordinator, device.device_id, port, field)
                    for port in A22_PORTS
                    for field in ("onDur", "offDur", "tMin", "tMax", "hMin", "hMax")]
        if is_x42(device):
            return [VivosunX42Number(coordinator, device.device_id, ("algo", "target", key), setting)
                    for key, setting in AI_SETTINGS.items()]
        return []

    watch_devices(entry, coordinator, async_add_entities, factory)
    watch_accessory(entry, coordinator, async_add_entities, "hmdf", lambda device_id: [
        VivosunX42Number(coordinator, device_id, path, setting)
        for path, setting in HUMIDITY_SETTINGS.items()
    ])


class VivosunH05MistLevel(CoordinatorEntity[VivosunCoordinator], NumberEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_name = "Manual mist level"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_manual_mist_level"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        state = shadow_slice(self.coordinator, self._device_id, "hmdf")
        return state.get("mode") == 0 and h05.writable(self.coordinator, self._device_id)

    @property
    def native_value(self) -> float | None:
        level = shadow_slice(self.coordinator, self._device_id, "hmdf").get("manual_level")
        return level if type(level) is int and 0 <= level <= 100 else None

    async def async_set_native_value(self, value: float) -> None:
        if not self.available or not 0 <= value <= 100 or int(value) != value:
            raise ServiceValidationError("Set an integer mist level from 0 to 100 in Manual mode")
        await h05.send(self.coordinator, self._device_id, mode=0, manu={"lv": int(value)})


class VivosunX42Number(CoordinatorEntity[VivosunCoordinator], NumberEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, path: Path, setting: Setting) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._path = path
        self._setting = setting
        self._attr_name = setting.name
        self._attr_unique_id = f"vivosun_growhub_{device_id}_{setting.key}"
        self._attr_native_min_value = setting.low / setting.scale
        self._attr_native_max_value = setting.high / setting.scale
        self._attr_native_step = setting.step / setting.scale
        self._attr_native_unit_of_measurement = setting.unit
        if setting.unit == UnitOfTemperature.CELSIUS:
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
        elif setting.unit == UnitOfTime.SECONDS:
            self._attr_device_class = NumberDeviceClass.DURATION

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return self.coordinator.x42_has(self._device_id, self._path)

    @property
    def native_value(self) -> float | None:
        return self._setting.decode(self.coordinator.x42_value(self._device_id, self._path))

    async def async_set_native_value(self, value: float) -> None:
        converted = (self._setting.unit == UnitOfTemperature.CELSIUS
                     and getattr(self, "hass", None) is not None
                     and self.unit_of_measurement == UnitOfTemperature.FAHRENHEIT)
        await self.coordinator.async_set_x42(self._device_id, self._path, value, round_to_step=converted)


class VivosunA22Number(CoordinatorEntity[VivosunCoordinator], NumberEntity):  # type: ignore[misc]
    """A22 firmware Cycle durations and automatic trigger thresholds."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, port: str, field: str) -> None:
        super().__init__(coordinator)
        if port not in A22_PORTS or field not in ("onDur", "offDur", "tMin", "tMax", "hMin", "hMax"):
            raise ValueError("Unknown A22 setting")
        self._device_id = device_id
        self._port = port
        self._field = field
        label = port.upper() if port.startswith("usb") else f"Outlet {port[-1]}"
        description = {
            "onDur": "Cycle On Duration", "offDur": "Cycle Off Duration",
            "tMin": "Low Temperature", "tMax": "High Temperature",
            "hMin": "Low Humidity", "hMax": "High Humidity",
        }[field]
        self._attr_name = f"{label} {description}"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_{port}_{field}"
        if field in ("onDur", "offDur"):
            self._attr_device_class = NumberDeviceClass.DURATION
            self._attr_native_min_value = 1
            self._attr_native_max_value = 86400
            self._attr_native_step = 1
            self._attr_native_unit_of_measurement = UnitOfTime.SECONDS
        elif field.startswith("t"):
            self._attr_device_class = NumberDeviceClass.TEMPERATURE
            self._attr_native_min_value = -40
            self._attr_native_max_value = 125
            self._attr_native_step = 0.1
            self._attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
        else:
            self._attr_native_min_value = 0
            self._attr_native_max_value = 100
            self._attr_native_step = 0.01
            self._attr_native_unit_of_measurement = PERCENTAGE

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def native_value(self) -> float | None:
        settings = self.coordinator.a22_settings(self._device_id, self._port)
        if self._field == "onDur":
            raw = settings.cycle.on
        elif self._field == "offDur":
            raw = settings.cycle.off
        else:
            raw = {
                "tMin": settings.auto.temp_low, "tMax": settings.auto.temp_high,
                "hMin": settings.auto.humidity_low, "hMax": settings.auto.humidity_high,
            }[self._field]
        if raw is None:
            return None
        return float(raw / 100) if self._field.startswith(("t", "h")) else float(raw)

    async def async_set_native_value(self, value: float) -> None:
        scale = 100 if self._field.startswith(("t", "h")) else 1
        raw = round(value * scale)
        if self._field in ("tMin", "tMax"):
            # HA converts display units before this call, which can produce fractions of a native step.
            raw = round(value * 10) * 10
        elif abs(value * scale - raw) > 1e-6:
            raise ServiceValidationError("A22 setting precision is invalid")
        await self.coordinator.async_set_a22_setting(
            self._device_id, self._port, "cycle" if self._field.endswith("Dur") else "auto", self._field, raw,
        )


class VivosunSeedSettingNumber(CoordinatorEntity[VivosunCoordinator], NumberEntity):  # type: ignore[misc]
    """Edit one stored stage recipe value without implying live actuator state."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, phase: int, key: str) -> None:
        super().__init__(coordinator)
        if phase not in (1, 2, 3) or key not in _SETTINGS:
            raise ValueError("Unsupported VSeed stage setting")
        self._device_id = device_id
        self._phase = phase
        self._key = key
        name, scale, unit = _SETTINGS[key]
        low, high, step = SETTING_LIMITS[key]
        self._scale = scale
        self._attr_name = f"{STAGES[phase]} {name}"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_stage{phase}_{key}"
        self._attr_native_min_value = low / scale
        self._attr_native_max_value = high / scale
        self._attr_native_step = step / scale
        self._attr_native_unit_of_measurement = unit
        self._attr_mode = NumberMode.BOX

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def native_value(self) -> float | None:
        stored = reported_seed(self.coordinator, self._device_id).get(f"stage{self._phase}")
        value = stored.get(self._key) if isinstance(stored, dict) else None
        return value / self._scale if type(value) is int else None

    async def async_set_native_value(self, value: float) -> None:
        """Publish the exact stored recipe field; reported echo owns the UI state."""
        scaled = value * self._scale
        if not scaled.is_integer():
            raise ValueError("VSeed setting precision is invalid")
        await self.coordinator.async_publish_shadow_update(
            command((f"stage{self._phase}", self._key), int(scaled)),
            device_id=self._device_id,
            qos=1,
        )
