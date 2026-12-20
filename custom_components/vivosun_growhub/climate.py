"""Climate platform for the Vivosun GrowHub integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    DOMAIN,
    MODE_AUTO,
    MODE_MANUAL,
    SENSOR_KEY_HEATER_OUTPUT,
    SENSOR_UNAVAILABLE_SENTINEL,
    TEMP_SCALE_FACTOR,
)
from .coordinator import VivosunCoordinator
from .discovery import watch_devices
from .entity_helpers import build_device_info, control_attributes, is_entity_available, sensor_slice, shadow_slice
from .shadow import (
    build_aircd_func_payload,
    build_aircd_on_payload,
    build_aircd_target_temp_payload,
    build_heat_mode_payload,
    build_heat_on_payload,
    build_heat_state_payload,
    build_heat_target_payload,
    build_heat_ttemp_payload,
)
from .x42 import watch_accessory

if TYPE_CHECKING:
    from collections.abc import Mapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData

_HEAT_PRESETS = ("manual", "auto")
_TURN_ON_FEATURE = getattr(ClimateEntityFeature, "TURN_ON", ClimateEntityFeature(0))
_TURN_OFF_FEATURE = getattr(ClimateEntityFeature, "TURN_OFF", ClimateEntityFeature(0))
_EXPLICIT_TURN_FEATURES = _TURN_ON_FEATURE | _TURN_OFF_FEATURE


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> RuntimeData:
    return cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vivosun climate entities from a config entry."""
    coordinator = _runtime(hass, entry).coordinator
    if coordinator is None:
        return

    def factory(device: VivosunDeviceInfo) -> list[ClimateEntity]:
        if device.device_type == "heater":
            return [VivosunHeaterClimateEntity(coordinator, entry, device.device_id)]
        if device.device_type == "air_conditioner":
            return [VivosunAirConditionerClimateEntity(coordinator, entry, device.device_id)]
        return []

    watch_devices(entry, coordinator, async_add_entities, factory)
    watch_accessory(entry, coordinator, async_add_entities, "heat", lambda device_id: [
        VivosunHeaterClimateEntity(coordinator, entry, device_id, paired=True),
    ])


class VivosunHeaterClimateEntity(CoordinatorEntity[VivosunCoordinator], ClimateEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_name = "Heater"
    _attr_min_temp = 0
    _attr_max_temp = 40
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _enable_turn_on_off_backwards_compatibility = ClimateEntityFeature(0) == _EXPLICIT_TURN_FEATURES

    def __init__(
        self, coordinator: VivosunCoordinator, entry: ConfigEntry, device_id: str, *, paired: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._paired = paired
        self._attr_unique_id = f"vivosun_growhub_{device_id}_climate"
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]

    @property
    def preset_modes(self) -> list[str]:
        device = self.coordinator.get_device(self._device_id)
        if self._paired or device is None or device.heater_uses_state_power:
            return []
        return list(_HEAT_PRESETS)

    @property
    def hvac_mode(self) -> HVACMode | None:
        if self._uses_state_power():
            state = self._heat_value("state")
            if type(state) is not int or state not in (0, 1):
                return None
            on = state == 1
        else:
            on = self._heat_value("on") is True
        return HVACMode.HEAT if on else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        if self._paired and self.coordinator.x42_ai_active(self._device_id) is not False:
            return None
        mode = self.hvac_mode
        if mode is None:
            return None
        if mode == HVACMode.OFF:
            return HVACAction.OFF
        if self._uses_state_power():
            if not self._paired:
                # ``state`` is power on these heaters, so it cannot tell heating from idle.
                # The point-log output level (``heat.lv``, % of max, 0 = idle) can (see #69).
                output = sensor_slice(self.coordinator, self._device_id).get(SENSOR_KEY_HEATER_OUTPUT)
                if type(output) is int and 0 <= output <= 100:
                    return HVACAction.HEATING if output > 0 else HVACAction.IDLE
            return None
        return HVACAction.HEATING if self._heat_value("state") == 1 else HVACAction.IDLE

    @property
    def native_target_temperature(self) -> float | None:
        if not self._uses_temperature():
            return None
        target = self._heat_value("target_temp")
        return target / TEMP_SCALE_FACTOR if type(target) is int and target != SENSOR_UNAVAILABLE_SENTINEL else None

    @property
    def native_current_temperature(self) -> float | None:
        key = "probe_temperature" if self._paired else "pTemp"
        raw = sensor_slice(self.coordinator, self._device_id).get(key)
        return raw / TEMP_SCALE_FACTOR if type(raw) is int and raw != SENSOR_UNAVAILABLE_SENTINEL else None

    @property
    def min_temp(self) -> float:
        limits = self._limits()
        return limits[0] if limits is not None else self._attr_min_temp

    @property
    def max_temp(self) -> float:
        limits = self._limits()
        return limits[1] if limits is not None else self._attr_max_temp

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if not self._paired:
            if not self._uses_temperature():
                return _EXPLICIT_TURN_FEATURES
            features = _EXPLICIT_TURN_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE
            return features | ClimateEntityFeature.PRESET_MODE if self.preset_modes else features
        if self._limits() is not None and self.coordinator.x42_has(self._device_id, ("heat", "tTemp")):
            return _EXPLICIT_TURN_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE
        return _EXPLICIT_TURN_FEATURES

    @property
    def preset_mode(self) -> str | None:
        if not self.preset_modes:
            return None
        mode = self._heat_value("mode")
        return ("auto" if mode == MODE_AUTO else "manual") if isinstance(mode, int) else None

    @property
    def available(self) -> bool:
        if self._paired:
            return self.coordinator.x42_paired(self._device_id, "heat")
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        attrs: dict[str, object] = {}
        if not self._paired and self._uses_state_power():
            state = shadow_slice(self.coordinator, self._device_id, "heat")
            if state.get("in_plan") == 0:
                attrs = control_attributes(state, "temperature")
            if attrs.get("control_basis") == "vpd":
                low, high = state.get("min_temp"), state.get("max_temp")
                if type(low) is int and type(high) is int and 0 <= low <= high <= 4000:
                    attrs.update(vpd_min_temperature_c=low / 100, vpd_max_temperature_c=high / 100)
        level = self._heat_value("level")
        if type(level) is int and (not self._paired or 0 <= level <= 100):
            attrs["reported_level" if self._paired else "level"] = level
        return attrs

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        on = hvac_mode == HVACMode.HEAT
        if self._paired:
            if hvac_mode not in (HVACMode.OFF, HVACMode.HEAT):
                raise ServiceValidationError("Unsupported heater HVAC mode")
            await self.coordinator.async_set_x42(self._device_id, ("heat", "state"), int(on))
            return
        payload = build_heat_state_payload(on) if self._uses_state_power() else build_heat_on_payload(on)
        await self.coordinator.async_publish_shadow_update(payload, device_id=self._device_id)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: object) -> None:
        temperature = kwargs.get("temperature")
        if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
            if self._paired:
                raise ServiceValidationError("Invalid heater temperature")
            return
        if self._paired:
            await self.coordinator.async_set_x42(
                self._device_id, ("heat", "tTemp"), temperature,
                round_to_step=self.coordinator.hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT,
            )
            return
        if not self._uses_temperature():
            raise ServiceValidationError("The heater must report Temperature control outside a recipe")
        target = round(temperature * TEMP_SCALE_FACTOR)
        payload = build_heat_ttemp_payload(target) if self._uses_state_power() else build_heat_target_payload(target)
        await self.coordinator.async_publish_shadow_update(payload, device_id=self._device_id)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if not self.preset_modes:
            raise ServiceValidationError("This heater does not support manual or auto presets")
        modes = {"auto": MODE_AUTO, "manual": MODE_MANUAL}
        if preset_mode in modes:
            await self.coordinator.async_publish_shadow_update(
                build_heat_mode_payload(modes[preset_mode]), device_id=self._device_id,
            )

    def _uses_temperature(self) -> bool:
        return self._paired or not self._uses_state_power() or (
            self._heat_value("vpd") == 0 and self._heat_value("in_plan") == 0
        )

    def _heat_value(self, field: str) -> object:
        if self._paired:
            raw = {"target_temp": "tTemp", "level": "lv"}.get(field, field)
            return self.coordinator.x42_value(self._device_id, ("heat", raw))
        return shadow_slice(self.coordinator, self._device_id, "heat").get(field)

    def _limits(self) -> tuple[float, float] | None:
        return self.coordinator.x42_heater_limits(self._device_id) if self._paired else None

    def _uses_state_power(self) -> bool:
        device = self.coordinator.get_device(self._device_id)
        return self._paired or (device is not None and device.heater_uses_state_power)


class VivosunAirConditionerClimateEntity(CoordinatorEntity[VivosunCoordinator], ClimateEntity):  # type: ignore[misc]
    """AeroLush C08 cooling controls. Other functions need device verification."""

    _attr_has_entity_name = True
    _attr_name = "Air Conditioner"
    _attr_supported_features = _EXPLICIT_TURN_FEATURES | ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_min_temp = 16
    _attr_max_temp = 32
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_target_temperature_step = 1
    _enable_turn_on_off_backwards_compatibility = ClimateEntityFeature(0) == _EXPLICIT_TURN_FEATURES

    def __init__(self, coordinator: VivosunCoordinator, entry: ConfigEntry, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_climate"
        self._attr_hvac_modes = [HVACMode.OFF, HVACMode.COOL]

    @property
    def min_temp(self) -> float:
        minimum = self._aircd_state().get("min_target_temp")
        if type(minimum) is int and 16 * TEMP_SCALE_FACTOR <= minimum <= 32 * TEMP_SCALE_FACTOR:
            return minimum / TEMP_SCALE_FACTOR
        return float(self._attr_min_temp)

    @property
    def hvac_mode(self) -> HVACMode | None:
        state = self._aircd_state()
        if state.get("state") == 0:
            return HVACMode.OFF
        if state.get("state") == 1 and state.get("func") == 1:
            return HVACMode.COOL
        return None

    @property
    def hvac_action(self) -> HVACAction | None:
        mode = self.hvac_mode
        if mode == HVACMode.OFF:
            return HVACAction.OFF
        if mode == HVACMode.COOL:
            return HVACAction.IDLE if self._aircd_state().get("pause") == 1 else HVACAction.COOLING
        return None

    @property
    def native_target_temperature(self) -> float | None:
        raw = self._aircd_state().get("target_temp")
        return raw / TEMP_SCALE_FACTOR if type(raw) is int and raw != SENSOR_UNAVAILABLE_SENTINEL else None

    @property
    def native_current_temperature(self) -> float | None:
        raw = sensor_slice(self.coordinator, self._device_id).get("pTemp")
        if type(raw) is int and raw != SENSOR_UNAVAILABLE_SENTINEL:
            return raw / TEMP_SCALE_FACTOR
        return None

    @property
    def current_humidity(self) -> float | None:
        raw = sensor_slice(self.coordinator, self._device_id).get("pHumi")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return raw / TEMP_SCALE_FACTOR
        return None

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        state = self._aircd_state()
        return {
            key: value
            for key, value in (("function", state.get("func")), ("wind_level", state.get("wind_level")))
            if isinstance(value, int)
        }

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            payload = build_aircd_on_payload(False)
        elif hvac_mode == HVACMode.COOL:
            payload = build_aircd_func_payload(1)
        else:
            return
        await self.coordinator.async_publish_shadow_update(payload, device_id=self._device_id)

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.COOL)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: object) -> None:
        temp = kwargs.get("temperature")
        if isinstance(temp, bool) or not isinstance(temp, (int, float)):
            return
        await self.coordinator.async_publish_shadow_update(
            build_aircd_target_temp_payload(round(temp * TEMP_SCALE_FACTOR)),
            device_id=self._device_id,
        )

    def _aircd_state(self) -> Mapping[str, object]:
        return shadow_slice(self.coordinator, self._device_id, "aircd")
