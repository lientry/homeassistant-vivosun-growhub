"""Native device-wallclock start times (A22 Cycle, X42 AI light, VSeed irrigation)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .a22 import a22_offset_to_time, a22_time_to_offset
from .const import DOMAIN
from .coordinator import VivosunCoordinator
from .devices import MODEL_A22
from .discovery import watch_devices
from .entity_helpers import build_device_info, is_entity_available
from .ports import A22_PORTS
from .vseed import STAGES, command, reported_seed
from .x42 import is_x42

if TYPE_CHECKING:
    from datetime import time

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import RuntimeData


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    """Create native start times for A22 ports, X42 AI light and VSeed irrigation stages."""
    runtime = cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])
    if runtime.coordinator is None:
        return
    coordinator = runtime.coordinator
    watch_devices(entry, coordinator, async_add_entities, lambda device: (
        [VivosunA22CycleStart(coordinator, device.device_id, port) for port in A22_PORTS]
        if device.model_token == MODEL_A22 else
        [VivosunX42LightStart(coordinator, device.device_id)] if is_x42(device) else
        [VivosunSeedIrrigationStart(coordinator, device.device_id, phase) for phase in (1, 2, 3)]
        if device.device_type == "vseed" else []
    ))


class VivosunX42LightStart(CoordinatorEntity[VivosunCoordinator], TimeEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_name = "AI Light Start"
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_ai_light_start"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return self.coordinator.x42_has(self._device_id, ("algo", "target", "lgtTim"))

    @property
    def native_value(self) -> time | None:
        raw = self.coordinator.x42_value(self._device_id, ("algo", "target", "lgtTim"))
        return a22_offset_to_time(raw) if raw is not None and 0 <= raw < 86400 else None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_set_x42(self._device_id, ("algo", "target", "lgtTim"), a22_time_to_offset(value))


class VivosunA22CycleStart(CoordinatorEntity[VivosunCoordinator], TimeEntity):  # type: ignore[misc]
    """Edit the firmware's seconds-of-day directly; never schedule HA actions."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, port: str) -> None:
        super().__init__(coordinator)
        if port not in A22_PORTS:
            raise ValueError("Unknown A22 port")
        self._device_id = device_id
        self._port = port
        label = port.upper() if port.startswith("usb") else f"Outlet {port[-1]}"
        self._attr_name = f"{label} Cycle Start"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_{port}_cycle_start"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def native_value(self) -> time | None:
        start = self.coordinator.a22_settings(self._device_id, self._port).cycle.start
        if start is None:
            return None
        try:
            return a22_offset_to_time(start)
        except ValueError:
            return None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_set_a22_setting(
            self._device_id, self._port, "cycle", "tOffset", a22_time_to_offset(value),
        )


class VivosunSeedIrrigationStart(CoordinatorEntity[VivosunCoordinator], TimeEntity):  # type: ignore[misc]
    """A VSeed stage recipe's first irrigation time (pumpOnTime, seconds of device day)."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:clock-outline"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, phase: int) -> None:
        super().__init__(coordinator)
        if phase not in (1, 2, 3):
            raise ValueError("Unsupported VSeed stage")
        self._device_id = device_id
        self._phase = phase
        self._attr_name = f"{STAGES[phase]} Irrigation Start"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_stage{phase}_pumpOnTime"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def native_value(self) -> time | None:
        stored = reported_seed(self.coordinator, self._device_id).get(f"stage{self._phase}")
        raw = stored.get("pumpOnTime") if isinstance(stored, dict) else None
        return a22_offset_to_time(raw) if type(raw) is int and 0 <= raw < 86400 else None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.async_publish_shadow_update(
            command((f"stage{self._phase}", "pumpOnTime"), a22_time_to_offset(value)),
            device_id=self._device_id,
            qos=1,
        )
