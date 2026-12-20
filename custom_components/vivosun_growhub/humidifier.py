"""Humidifier platform for the Vivosun GrowHub integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.humidifier import (
    HumidifierDeviceClass,
    HumidifierEntity,
)
from homeassistant.components.humidifier.const import HumidifierEntityFeature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import h05
from .const import DOMAIN, H09_MODE_AUTO, H09_MODE_MANUAL, MODE_AUTO, MODE_MANUAL, TEMP_SCALE_FACTOR
from .coordinator import VivosunCoordinator
from .devices import MODEL_H05
from .discovery import watch_devices
from .entity_helpers import build_device_info, control_attributes, is_entity_available, sensor_slice, shadow_slice
from .shadow import (
    build_dhmdf_on_payload,
    build_dhmdf_target_payload,
    build_h09_auto_payload,
    build_h09_manual_payload,
    build_hmdf_mode_payload,
    build_hmdf_on_payload,
    build_hmdf_target_payload,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData

_HMDF_MODES = ("manual", "auto")
_TURN_ON_FEATURE = getattr(HumidifierEntityFeature, "TURN_ON", HumidifierEntityFeature(0))
_TURN_OFF_FEATURE = getattr(HumidifierEntityFeature, "TURN_OFF", HumidifierEntityFeature(0))
_EXPLICIT_TURN_FEATURES = _TURN_ON_FEATURE | _TURN_OFF_FEATURE


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> RuntimeData:
    return cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vivosun humidifier and dehumidifier entities from a config entry."""
    coordinator = _runtime(hass, entry).coordinator
    if coordinator is None:
        return

    def factory(device: VivosunDeviceInfo) -> list[HumidifierEntity]:
        if device.device_type == "humidifier":
            entity_type = {
                MODEL_H05: VivosunH05HumidifierEntity,
                "VSHUMH09": VivosunH09HumidifierEntity,
            }.get(device.model_token, VivosunHumidifierEntity)
            return [entity_type(coordinator, device.device_id)]
        if device.device_type == "dehumidifier":
            return [VivosunDehumidifierEntity(coordinator, device.device_id)]
        return []

    watch_devices(entry, coordinator, async_add_entities, factory)

class VivosunHumidifierEntity(CoordinatorEntity[VivosunCoordinator], HumidifierEntity):  # type: ignore[misc]
    """Representation of a Vivosun AeroStream humidifier."""

    _attr_has_entity_name = True
    _attr_name = "Humidifier"
    _attr_device_class = HumidifierDeviceClass.HUMIDIFIER
    _attr_supported_features = _EXPLICIT_TURN_FEATURES | HumidifierEntityFeature.MODES
    _attr_min_humidity = 0
    _attr_max_humidity = 100
    _enable_turn_on_off_backwards_compatibility = HumidifierEntityFeature(0) == _EXPLICIT_TURN_FEATURES

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the humidifier entity."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_humidifier"
        self._attr_available_modes = list(_HMDF_MODES)

    @property
    def is_on(self) -> bool | None:
        """Return whether the humidifier is on."""
        hmdf = self._hmdf_state()
        on = hmdf.get("on")
        if isinstance(on, bool):
            return on
        return None

    @property
    def target_humidity(self) -> float | None:
        """Return the target humidity percentage."""
        hmdf = self._hmdf_state()
        target = hmdf.get("target_humidity")
        if isinstance(target, int):
            return target / TEMP_SCALE_FACTOR
        return None

    @property
    def current_humidity(self) -> float | None:
        """Return the current humidity from probe sensor."""
        sensors = sensor_slice(self.coordinator, self._device_id)
        raw = sensors.get("pHumi")
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw / TEMP_SCALE_FACTOR
        return None

    @property
    def mode(self) -> str | None:
        """Return the current humidifier mode."""
        hmdf = self._hmdf_state()
        mode = hmdf.get("mode")
        if isinstance(mode, int):
            return "auto" if mode == MODE_AUTO else "manual"
        return None

    @property
    def available(self) -> bool:
        """Return entity availability."""
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this entity."""
        return build_device_info(self.coordinator, self._device_id)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return additional humidifier state attributes."""
        hmdf = self._hmdf_state()
        attrs: dict[str, object] = {}
        level = hmdf.get("level")
        if isinstance(level, int):
            attrs["level"] = level
        water_warning = hmdf.get("water_warning")
        if isinstance(water_warning, bool):
            attrs["water_warning"] = water_warning
        return attrs

    async def async_turn_on(self, **kwargs: object) -> None:
        """Turn on the humidifier."""
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_hmdf_on_payload(True), device_id=self._device_id
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        """Turn off the humidifier."""
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_hmdf_on_payload(False), device_id=self._device_id
        )

    async def async_set_humidity(self, humidity: int) -> None:
        """Set target humidity percentage."""
        target_raw = int(humidity * TEMP_SCALE_FACTOR)
        await self.coordinator.async_publish_shadow_update(
            build_hmdf_target_payload(target_raw), device_id=self._device_id
        )

    async def async_set_mode(self, mode: str) -> None:
        """Set humidifier mode (manual or auto)."""
        if mode == "auto":
            await self.coordinator.async_publish_shadow_update(
                build_hmdf_mode_payload(MODE_AUTO), device_id=self._device_id
            )
        elif mode == "manual":
            await self.coordinator.async_publish_shadow_update(
                build_hmdf_mode_payload(MODE_MANUAL), device_id=self._device_id
            )

    def _hmdf_state(self) -> Mapping[str, object]:
        return shadow_slice(self.coordinator, self._device_id, "hmdf")


class VivosunH05HumidifierEntity(VivosunHumidifierEntity):
    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator, device_id)
        self._attr_available_modes = list(h05.MODES)

    @property
    def mode(self) -> str | None:
        state = self._hmdf_state()
        if state.get("in_plan") == 1:
            return None
        mode = state.get("mode")
        return next((name for name, code in h05.MODES.items() if code == mode), None)

    @property
    def is_on(self) -> bool | None:
        if self.mode == "manual":
            level = self._hmdf_state().get("manual_level")
            return level > 0 if type(level) is int and 0 <= level <= 100 else None
        return True if self.mode is not None else None

    def _uses_humidity_target(self) -> bool:
        return self.mode == "auto" and self._hmdf_state().get("vpd") == 0

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        attrs = super().extra_state_attributes
        if self.mode == "auto":
            attrs.update(control_attributes(self._hmdf_state(), "humidity"))
        return attrs

    @property
    def target_humidity(self) -> float | None:
        return super().target_humidity if self._uses_humidity_target() else None

    async def async_turn_on(self, **kwargs: object) -> None:
        if self.is_on and h05.writable(self.coordinator, self._device_id):
            return
        await self.async_set_mode("manual")

    async def async_turn_off(self, **kwargs: object) -> None:
        await h05.send(self.coordinator, self._device_id, mode=0, manu={"lv": 0})

    async def async_set_humidity(self, humidity: int) -> None:
        if not self._uses_humidity_target() or not 0 <= humidity <= 100:
            raise ServiceValidationError("Set a humidity target only in humidity-controlled Auto mode")
        await h05.send(self.coordinator, self._device_id, auto={"tHumi": humidity * TEMP_SCALE_FACTOR})

    async def async_set_mode(self, mode: str) -> None:
        if mode not in h05.MODES:
            raise ServiceValidationError("Unsupported H05 mode")
        settings = {"manu": {"lv": self.coordinator.h05_restore_level(self._device_id)}} if mode == "manual" else {}
        await h05.send(self.coordinator, self._device_id, mode=h05.MODES[mode], **settings)


class VivosunH09HumidifierEntity(VivosunHumidifierEntity):
    """H09 controls use mode and nested setpoints instead of the older on/targetHumi fields."""

    @property
    def is_on(self) -> bool | None:
        hmdf = self._hmdf_state()
        if hmdf.get("mode") == H09_MODE_AUTO:
            return True
        if hmdf.get("mode") == H09_MODE_MANUAL:
            level = hmdf.get("level")
            return level > 0 if isinstance(level, int) else None
        return None

    @property
    def mode(self) -> str | None:
        hmdf = self._hmdf_state()
        if hmdf.get("mode") == H09_MODE_AUTO:
            return "auto"
        if hmdf.get("mode") == H09_MODE_MANUAL and self.is_on:
            return "manual"
        return None

    async def async_turn_on(self, **kwargs: object) -> None:
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_h09_auto_payload(), device_id=self._device_id
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_h09_manual_payload(0), device_id=self._device_id
        )

    async def async_set_humidity(self, humidity: int) -> None:
        await self.coordinator.async_publish_shadow_update(
            build_h09_auto_payload(int(humidity * TEMP_SCALE_FACTOR)),
            device_id=self._device_id,
        )

    async def async_set_mode(self, mode: str) -> None:
        if mode == "auto":
            payload = build_h09_auto_payload()
        elif mode == "manual":
            payload = build_h09_manual_payload(50)
        else:
            return
        await self.coordinator.async_publish_shadow_update(payload, device_id=self._device_id)


class VivosunDehumidifierEntity(CoordinatorEntity[VivosunCoordinator], HumidifierEntity):  # type: ignore[misc]
    """Representation of a Vivosun AeroDrain dehumidifier."""

    _attr_has_entity_name = True
    _attr_name = "Dehumidifier"
    _attr_device_class = HumidifierDeviceClass.DEHUMIDIFIER
    _attr_supported_features = _EXPLICIT_TURN_FEATURES
    _attr_min_humidity = 30
    _attr_max_humidity = 90
    _enable_turn_on_off_backwards_compatibility = HumidifierEntityFeature(0) == _EXPLICIT_TURN_FEATURES

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the dehumidifier entity."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_dehumidifier"

    @property
    def is_on(self) -> bool | None:
        """Return whether the dehumidifier is active (not paused)."""
        dhmdf = self._dhmdf_state()
        on = dhmdf.get("on")
        if isinstance(on, bool):
            return on
        return None

    @property
    def target_humidity(self) -> float | None:
        """Return the target humidity percentage."""
        dhmdf = self._dhmdf_state()
        target = dhmdf.get("target_humidity")
        if isinstance(target, int):
            return target / TEMP_SCALE_FACTOR
        return None

    @property
    def current_humidity(self) -> float | None:
        """Return the current humidity from probe sensor when available."""
        sensors = sensor_slice(self.coordinator, self._device_id)
        raw = sensors.get("pHumi")
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw / TEMP_SCALE_FACTOR
        return None

    @property
    def available(self) -> bool:
        """Return entity availability."""
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this entity."""
        return build_device_info(self.coordinator, self._device_id)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Unpause the dehumidifier."""
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_dhmdf_on_payload(True), device_id=self._device_id
        )

    async def async_turn_off(self, **kwargs: object) -> None:
        """Pause the dehumidifier."""
        _ = kwargs
        await self.coordinator.async_publish_shadow_update(
            build_dhmdf_on_payload(False), device_id=self._device_id
        )

    async def async_set_humidity(self, humidity: int) -> None:
        """Set target humidity percentage."""
        target_raw = int(humidity * TEMP_SCALE_FACTOR)
        await self.coordinator.async_publish_shadow_update(
            build_dhmdf_target_payload(target_raw), device_id=self._device_id
        )

    def _dhmdf_state(self) -> Mapping[str, object]:
        return shadow_slice(self.coordinator, self._device_id, "dhmdf")
