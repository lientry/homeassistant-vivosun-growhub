"""Fan platform for the Vivosun GrowHub integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, cast

import probatio as vol
from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import async_get_current_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    OPTION_CFAN_OSCILLATION_CONTROLLERS,
)
from .controls import (
    Control,
    control_is_selected,
    controller_modes,
    duct_preset_mode,
    mode_name,
    require_normal_preset,
    require_selected_control,
    selected_modes,
)
from .coordinator import VivosunCoordinator
from .discovery import watch_devices
from .entity_helpers import build_device_info, cycle_attributes, is_entity_available, shadow_slice
from .shadow import (
    build_cfan_level_payload,
    build_cfan_oscillate_payload,
    build_dfan_auto_threshold_payload,
    build_dfan_level_payload,
    cfan_percentage_to_shadow,
    cfan_shadow_to_percentage,
    dfan_percentage_to_shadow,
    dfan_shadow_to_percentage,
)

_CIRCULATION_PRESETS = ["natural_wind"]
_DEFAULT_TURN_ON_PERCENTAGE = 10
_TURN_ON_FEATURE = getattr(FanEntityFeature, "TURN_ON", FanEntityFeature(0))
_TURN_OFF_FEATURE = getattr(FanEntityFeature, "TURN_OFF", FanEntityFeature(0))
_EXPLICIT_TURN_FEATURES = _TURN_ON_FEATURE | _TURN_OFF_FEATURE

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> RuntimeData:
    return cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vivosun fan entities and entity services."""
    coordinator = _runtime(hass, entry).coordinator
    if coordinator is None:
        return

    def factory(device: VivosunDeviceInfo) -> list[_VivosunFanBase]:
        if device.device_type != "controller":
            return []
        result: list[_VivosunFanBase] = []
        if control_is_selected(coordinator, device.device_id, "cFan"):
            result.append(VivosunCirculationFanEntity(coordinator, device.device_id, entry=entry))
        if control_is_selected(coordinator, device.device_id, "dFan"):
            result.append(VivosunDuctFanEntity(coordinator, device.device_id))
        return result

    platform = async_get_current_platform()
    watch_devices(entry, coordinator, async_add_entities, factory, control_platform=platform)
    platform.async_register_entity_service(
        "set_duct_fan_auto_threshold",
        {
            vol.Required("field"): str,
            vol.Optional("value"): vol.Any(None, vol.Coerce(int)),
        },
        "async_set_auto_threshold",
    )


class _VivosunFanBase(CoordinatorEntity[VivosunCoordinator], FanEntity):  # type: ignore[misc]
    """Common base for Vivosun fan entities."""

    _attr_has_entity_name = True
    _attr_speed_count = 10
    _manual_channel: Control
    _enable_turn_on_off_backwards_compatibility = FanEntityFeature(0) == _EXPLICIT_TURN_FEATURES

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the fan base entity."""
        super().__init__(coordinator)
        self._device_id = device_id

    @property
    def available(self) -> bool:
        """Return entity availability."""
        return (is_entity_available(self.coordinator, self._device_id)
                and control_is_selected(self.coordinator, self._device_id, self._manual_channel))

    @property
    def is_on(self) -> bool:
        """Return whether the fan is on."""
        percentage = self.percentage
        return bool((percentage is not None and percentage > 0) or self.preset_mode == "natural_wind")

    @property
    def device_info(self) -> DeviceInfo:
        """Return shared device info for this entity."""
        return build_device_info(self.coordinator, self._device_id)

    async def async_turn_on(
        self,
        percentage: int | None = None,
        preset_mode: str | None = None,
        **kwargs: object,
    ) -> None:
        """Turn the fan on, optionally applying preset mode and target percentage."""
        require_selected_control(self.coordinator, self._device_id, self._manual_channel)
        requested_preset = preset_mode
        if requested_preset is None:
            raw_preset = kwargs.get("preset_mode")
            if isinstance(raw_preset, str):
                requested_preset = raw_preset
        requested_percentage = percentage
        if requested_percentage is None:
            raw_percentage = kwargs.get("percentage")
            if isinstance(raw_percentage, int):
                requested_percentage = raw_percentage

        if requested_preset == "cycle" and requested_percentage is not None:
            raise ValueError("Cycle selects a saved program without a manual speed")

        if requested_preset is not None:
            if (requested_preset != "manual" or requested_percentage is not None) and (
                requested_preset in selected_modes(self.coordinator, self._device_id, self._manual_channel)
            ):
                require_normal_preset(self.coordinator, self._device_id)
            if requested_percentage is None and requested_preset != "manual":
                await self.async_set_preset_mode(requested_preset)
                return
            if requested_preset not in (self.preset_modes or []):
                raise ValueError(f"Unsupported {self._manual_channel} preset: {requested_preset}")

        # A bare ON must not replace an already active cFan breeze with level 1.
        if (self._manual_channel == "cFan" and requested_preset is None
                and requested_percentage is None and self.preset_mode == "natural_wind"):
            return

        target = requested_percentage if requested_percentage is not None else self.percentage
        if requested_percentage is None and requested_preset is None and not self.is_on and (
            target is None or target <= 0
        ):
            selection = (
                self.coordinator.remembered_manual_selection(self._device_id, self._manual_channel)
                if self.coordinator.manual_restore_allowed(self._device_id, self._manual_channel) else None
            )
            if selection == "natural_wind" and self._manual_channel == "cFan":
                await self.coordinator.async_publish_shadow_update(
                    build_cfan_level_payload(200), device_id=self._device_id,
                )
                return
            if type(selection) is int:
                target = selection
        if target is None or target <= 0:
            target = _DEFAULT_TURN_ON_PERCENTAGE
        if requested_percentage is not None and requested_percentage > 0:
            await self.async_set_percentage(target)
        else:
            await self._async_write_percentage(target, remember=False)

    async def _async_write_percentage(self, percentage: int, *, remember: bool) -> None:
        """Subclass publisher separating explicit selection from ON defaults."""
        raise NotImplementedError

    async def async_turn_off(self, **kwargs: object) -> None:
        """Turn the fan off."""
        require_selected_control(self.coordinator, self._device_id, self._manual_channel)
        _ = kwargs
        await self.async_set_percentage(0)

class VivosunCirculationFanEntity(_VivosunFanBase):
    """Representation of the circulation fan (cFan)."""

    _attr_name = "Circulation Fan"
    _attr_translation_key = "circulation_fan"
    _attr_supported_features = (
        _EXPLICIT_TURN_FEATURES
        | FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
    )
    _attr_preset_modes = _CIRCULATION_PRESETS
    _manual_channel = "cFan"

    def __init__(
        self, coordinator: VivosunCoordinator, device_id: str, *, entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the circulation fan entity."""
        super().__init__(coordinator, device_id)
        self._config_entry = entry
        self._attr_unique_id = f"vivosun_growhub_{device_id}_cfan"

    @property
    def _oscillation_enabled(self) -> bool:
        """Consult current options so stale entity references cannot bypass the opt-in."""
        entry = self._config_entry
        if entry is None:
            return False
        selected = entry.options.get(OPTION_CFAN_OSCILLATION_CONTROLLERS, [])
        return isinstance(selected, list) and self._device_id in selected

    @property
    def supported_features(self) -> FanEntityFeature:
        """Advertise oscillation only when this controller was opted in."""
        if self._oscillation_enabled:
            return self._attr_supported_features | FanEntityFeature.OSCILLATE
        return self._attr_supported_features

    @property
    def percentage(self) -> int | None:
        """Return the current fan speed percentage."""
        return cfan_shadow_to_percentage(_as_int(self._cfan_state().get("level")))

    @property
    def oscillating(self) -> bool | None:
        """Return whether oscillation is enabled."""
        if not self._oscillation_enabled:
            return None
        oscillating = self._cfan_state().get("oscillating")
        if isinstance(oscillating, bool):
            return oscillating
        return None

    @property
    def preset_mode(self) -> str | None:
        """Return current circulation fan preset mode."""
        operation = self._operation_mode
        if operation == "cycle":
            return "cycle"
        if _as_int(self._cfan_state().get("level")) == 200:
            return "natural_wind"
        return operation

    @property
    def preset_modes(self) -> list[str]:
        return [*selected_modes(self.coordinator, self._device_id, "cFan"), *_CIRCULATION_PRESETS]

    @property
    def _operation_mode(self) -> str | None:
        modes = selected_modes(self.coordinator, self._device_id, "cFan")
        return mode_name(modes, self.coordinator.reported_operation_mode(self._device_id, "cFan")) if modes else None

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Show genuine reported mode and stored Cycle settings."""
        state = self._cfan_state()
        device = self.coordinator.get_device(self._device_id)
        attributes = cycle_attributes("cFan", state)
        if controller_modes(device, "cFan"):
            attributes["operation_mode"] = self._operation_mode
        return attributes

    async def async_set_percentage(self, percentage: int) -> None:
        """Set circulation fan speed percentage."""
        await self._async_write_percentage(percentage, remember=True)

    async def _async_write_percentage(self, percentage: int, *, remember: bool) -> None:
        require_selected_control(self.coordinator, self._device_id, "cFan")
        level = cfan_percentage_to_shadow(percentage)
        if remember and percentage > 0 and self.coordinator.manual_memory_enabled(self._device_id, "cFan"):
            await self.coordinator.async_publish_selected_fan_level(
                device_id=self._device_id, channel="cFan", shadow_level=level,
            )
        else:
            await self.coordinator.async_publish_shadow_update(
                build_cfan_level_payload(level), device_id=self._device_id,
            )

    async def async_oscillate(self, oscillating: bool) -> None:
        """Set circulation fan oscillation."""
        require_selected_control(self.coordinator, self._device_id, "cFan")
        if not self._oscillation_enabled:
            raise ServiceValidationError(
                "Oscillation control is disabled for this circulation fan. "
                "Enable it in Vivosun integration options only if the Vivosun app offers this control."
            )
        await self.coordinator.async_publish_shadow_update(
            build_cfan_oscillate_payload(oscillating), device_id=self._device_id
        )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set circulation fan preset mode."""
        require_selected_control(self.coordinator, self._device_id, "cFan")
        modes = selected_modes(self.coordinator, self._device_id, "cFan")
        if preset_mode in modes:
            require_normal_preset(self.coordinator, self._device_id)
            await self.coordinator.async_publish_shadow_update(
                {"state": {"desired": {"cFan": {"mode": modes[preset_mode]}}}},
                device_id=self._device_id,
            )
            return
        if preset_mode == "natural_wind":
            if self.coordinator.manual_memory_enabled(self._device_id, "cFan"):
                await self.coordinator.async_publish_selected_fan_level(
                    device_id=self._device_id, channel="cFan", shadow_level=200,
                )
            else:
                await self.coordinator.async_publish_shadow_update(
                    build_cfan_level_payload(200), device_id=self._device_id,
                )
            return
        raise ValueError(f"Unsupported circulation fan preset: {preset_mode}")

    def _cfan_state(self) -> Mapping[str, object]:
        return shadow_slice(self.coordinator, self._device_id, "cFan")


class VivosunDuctFanEntity(_VivosunFanBase):
    """Representation of the duct fan (dFan)."""

    _attr_name = "Duct Fan"
    _attr_translation_key = "duct_fan"
    _attr_supported_features = (
        _EXPLICIT_TURN_FEATURES
        | FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
    )
    _manual_channel = "dFan"

    @property
    def is_on(self) -> bool:
        """Auto is logically running even when current output is zero."""
        return self.preset_mode == "auto" or super().is_on

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the duct fan entity."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"vivosun_growhub_{device_id}_dfan"

    @property
    def percentage(self) -> int | None:
        """Return the current fan speed percentage."""
        return dfan_shadow_to_percentage(_as_int(self._dfan_state().get("level")))

    @property
    def preset_mode(self) -> str | None:
        """Expose only supported commands as selectable presets."""
        return duct_preset_mode(self.coordinator, self._device_id, self._dfan_state().get("mode"))

    @property
    def preset_modes(self) -> list[str]:
        return list(controller_modes(self.coordinator.get_device(self._device_id), "dFan"))

    @property
    def supported_features(self) -> FanEntityFeature:
        if not self.preset_modes:
            return self._attr_supported_features & ~FanEntityFeature.PRESET_MODE
        return self._attr_supported_features

    @property
    def _operation_mode(self) -> str | None:
        modes = controller_modes(self.coordinator.get_device(self._device_id), "dFan")
        return mode_name(modes, self.coordinator.reported_operation_mode(self._device_id, "dFan"))

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Expose the read-only operation and dFan auto-threshold settings."""
        auto = self._dfan_auto_state()
        attributes: dict[str, object] = {"operation_mode": self._operation_mode}
        attributes.update(cycle_attributes("dFan", self._dfan_state()))
        readable: dict[str, object] = {}
        for field, label in (("lvMin", "min_speed_percent"), ("lvMax", "max_speed_percent")):
            value = auto.get(field)
            if type(value) is int and 0 <= value <= 100:
                readable[label] = dfan_shadow_to_percentage(value)
        for field, label in (("tMin", "min_temperature_c"), ("tMax", "max_temperature_c")):
            value = auto.get(field)
            if type(value) is int and -4000 <= value <= 12500:
                readable[label] = value / 100
        for field, label in (("hMin", "min_humidity_percent"), ("hMax", "max_humidity_percent")):
            value = auto.get(field)
            if type(value) is int and 0 <= value <= 10000:
                readable[label] = value / 100
        for field, label in (("vpdMin", "min_vpd_kpa"), ("vpdMax", "max_vpd_kpa")):
            value = auto.get(field)
            if type(value) is int and 0 <= value <= 2000:
                readable[label] = value / 100
        if readable:
            attributes["auto_settings"] = readable
        return attributes

    async def async_set_percentage(self, percentage: int) -> None:
        """Set duct fan speed percentage."""
        await self._async_write_percentage(percentage, remember=True)

    async def _async_write_percentage(self, percentage: int, *, remember: bool) -> None:
        require_selected_control(self.coordinator, self._device_id, "dFan")
        level = dfan_percentage_to_shadow(percentage)
        if remember and percentage > 0 and self.coordinator.manual_memory_enabled(self._device_id, "dFan"):
            await self.coordinator.async_publish_selected_fan_level(
                device_id=self._device_id, channel="dFan", shadow_level=level,
            )
        else:
            await self.coordinator.async_publish_shadow_update(
                build_dfan_level_payload(level), device_id=self._device_id,
            )

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set duct fan preset mode."""
        require_selected_control(self.coordinator, self._device_id, "dFan")
        modes = selected_modes(self.coordinator, self._device_id, "dFan")
        if preset_mode in modes:
            require_normal_preset(self.coordinator, self._device_id)
            await self.coordinator.async_publish_shadow_update(
                {"state": {"desired": {"dFan": {"mode": modes[preset_mode]}}}}, device_id=self._device_id
            )
            return
        raise ValueError(f"Unsupported duct fan preset: {preset_mode}")

    async def async_set_auto_threshold(self, field: str, value: int | None = None) -> None:
        """Set a duct fan auto-threshold field."""
        require_selected_control(self.coordinator, self._device_id, "dFan")
        await self.coordinator.async_publish_shadow_update(
            build_dfan_auto_threshold_payload(field, value), device_id=self._device_id
        )

    def _dfan_state(self) -> Mapping[str, object]:
        return shadow_slice(self.coordinator, self._device_id, "dFan")

    def _dfan_auto_state(self) -> Mapping[str, object]:
        auto = self._dfan_state().get("auto")
        if isinstance(auto, Mapping):
            return cast("Mapping[str, object]", auto)
        return {}


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None
