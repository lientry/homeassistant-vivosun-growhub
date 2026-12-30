"""Select entities for Vivosun device modes."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, cast

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import async_get_current_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MODE_CYCLE, MODE_MANUAL, OPTION_SPECTRUM_CONTROLLERS
from .controls import (
    control_is_selected,
    controller_modes,
    mode_name,
    require_normal_preset,
    require_selected_control,
    selected_modes,
)
from .coordinator import VivosunCoordinator
from .devices import MODEL_A22, MODEL_E25
from .discovery import watch_devices
from .entity_helpers import build_device_info, is_entity_available, shadow_slice
from .ports import A22_PORTS
from .shadow import build_light_mode_payload, build_light_spectrum_payload
from .vseed import PUMP_MODES, STAGES, command, pump_mode_name, reported_seed, stage_name
from .x42 import AI_POLICY, is_x42

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData

OPTION_STOPPED = "Stopped"
OPTION_QUICK_CYCLE = "Quick Cycle"
OPTION_REFINE_CYCLE = "Refine Cycle"
OPTION_CURE_ONLY = "Cure Only"
OPTION_COLD_STORE = "Cold Store"
OPTION_EXTRACT_CURE = "Extract Cure"
SPECTRUM_PRESETS = {"Seedling": 20, "Vegetative": 50, "Bloom": 100}

_MODE_CONT_IDS: dict[str, str] = {
    OPTION_QUICK_CYCLE: "234193+1756947323",
    OPTION_REFINE_CYCLE: "234194+1756947323",
    OPTION_CURE_ONLY: "234195+1756947324",
    OPTION_COLD_STORE: "234196+1756947324",
    OPTION_EXTRACT_CURE: "234197+1757484248",
}
_PREFIX_TO_MODE: dict[str, str] = {
    cont_id.split("+", maxsplit=1)[0]: name for name, cont_id in _MODE_CONT_IDS.items()
}


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> RuntimeData:
    return cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vivosun select entities from a config entry."""
    coordinator = _runtime(hass, entry).coordinator
    if coordinator is None:
        return
    def factory(device: VivosunDeviceInfo) -> list[SelectEntity]:
        if device.model_token == MODEL_A22:
            return [VivosunA22ModeSelect(coordinator, device.device_id, port) for port in A22_PORTS]
        if device.device_type == "curing_box":
            return [VivosunCureModeSelect(coordinator, device.device_id)]
        if device.device_type == "vseed":
            return [
                VivosunSeedStageSelect(coordinator, device.device_id),
                *(VivosunSeedIrrigationModeSelect(coordinator, device.device_id, phase) for phase in (1, 2, 3)),
            ]
        result: list[SelectEntity] = []
        if is_x42(device):
            result.append(VivosunX42AILevel(coordinator, device.device_id))
        if selected_modes(coordinator, device.device_id, "light"):
            result.append(VivosunLightModeSelect(coordinator, device.device_id))
        if (control_is_selected(coordinator, device.device_id, "light")
                and device.device_id in entry.options.get(OPTION_SPECTRUM_CONTROLLERS, [])):
            result.append(VivosunSpectrumSelect(coordinator, device.device_id))
        return result

    watch_devices(entry, coordinator, async_add_entities, factory, control_platform=async_get_current_platform())


class VivosunX42AILevel(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_name = "AI Level"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_ai_level"
        self._attr_options = list(AI_POLICY)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return self.coordinator.x42_has(self._device_id, ("algo", "target", "policy"))

    @property
    def current_option(self) -> str | None:
        raw = self.coordinator.x42_value(self._device_id, ("algo", "target", "policy"))
        return next((name for name, value in AI_POLICY.items() if value == raw), None)

    async def async_select_option(self, option: str) -> None:
        if option not in AI_POLICY:
            raise ServiceValidationError("Unknown X42 AI level")
        await self.coordinator.async_set_x42(self._device_id, ("algo", "target", "policy"), AI_POLICY[option])


class VivosunLightModeSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Select the saved light program without writing its settings or level."""

    _attr_has_entity_name = True
    _attr_name = "Grow Light Mode"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        modes = controller_modes(coordinator.get_device(device_id), "light")
        self._attr_options = [name.capitalize() for name in modes]
        self._attr_unique_id = f"vivosun_growhub_{device_id}_light_mode"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return (is_entity_available(self.coordinator, self._device_id)
                and bool(selected_modes(self.coordinator, self._device_id, "light")))

    @property
    def current_option(self) -> str | None:
        mode = self.coordinator.reported_operation_mode(self._device_id, "light")
        name = mode_name(selected_modes(self.coordinator, self._device_id, "light"), mode)
        return name.capitalize() if name is not None else None

    async def async_select_option(self, option: str) -> None:
        require_selected_control(self.coordinator, self._device_id, "light")
        modes = selected_modes(self.coordinator, self._device_id, "light")
        if option not in self._attr_options:
            raise ServiceValidationError("Unsupported light program mode")
        code = modes.get(option.lower())
        if code is None:
            raise ServiceValidationError("Light program modes are not supported for this controller")
        require_normal_preset(self.coordinator, self._device_id)
        await self.coordinator.async_publish_shadow_update(
            build_light_mode_payload(code),
            device_id=self._device_id,
        )


class VivosunA22ModeSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Configure the A22 firmware mode for one physical output."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:cog-outline"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, port: str) -> None:
        super().__init__(coordinator)
        if port not in A22_PORTS:
            raise ValueError("Unknown A22 port")
        self._device_id = device_id
        self._port = port
        self._attr_options = ["Manual", "Cycle", "Auto"]
        label = port.upper() if port.startswith("usb") else f"Outlet {port[-1]}"
        self._attr_name = f"{label} Mode"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_{port}_mode"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def current_option(self) -> str | None:
        mode = self.coordinator.a22_settings(self._device_id, self._port).status.mode
        return self._attr_options[mode] if type(mode) is int and mode in (0, 1, 2) else None

    async def async_select_option(self, option: str) -> None:
        if option not in self._attr_options:
            raise ServiceValidationError("Unsupported A22 mode")
        await self.coordinator.async_set_a22_mode(self._device_id, self._port, self._attr_options.index(option))


class VivosunSpectrumSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Vivosun app growth-spectrum presets, enabled per controller."""

    _attr_has_entity_name = True
    _attr_name = "Spectrum"
    _attr_icon = "mdi:palette"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_spectrum"
        self._attr_options = list(SPECTRUM_PRESETS)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return (is_entity_available(self.coordinator, self._device_id)
                and control_is_selected(self.coordinator, self._device_id, "light"))

    @property
    def current_option(self) -> str | None:
        reported = shadow_slice(self.coordinator, self._device_id, "confirmed_spectrum")
        value = reported.get("spec")
        return next((label for label, code in SPECTRUM_PRESETS.items() if type(value) is int and code == value), None)

    async def async_select_option(self, option: str) -> None:
        if option not in SPECTRUM_PRESETS:
            raise ServiceValidationError(f"Unknown spectrum preset: {option}")
        if not self.available:
            raise HomeAssistantError("Spectrum controller is unavailable")
        mode = self.coordinator.reported_unplanned_mode(self._device_id, "light")
        device = self.coordinator.get_device(self._device_id)
        cycle = mode == MODE_CYCLE and device is not None and device.model_token == MODEL_E25
        if mode != MODE_MANUAL and not cycle:
            raise ServiceValidationError("Spectrum requires manual mode or supported Cycle with no active plan")
        await self.coordinator.async_publish_shadow_update(
            build_light_spectrum_payload(SPECTRUM_PRESETS[option], cycle=cycle), device_id=self._device_id, qos=1
        )


class VivosunSeedStageSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Select the S40 growth stage; reflect only reported firmware state."""

    _attr_has_entity_name = True
    _attr_name = "Growth Stage"
    _attr_icon = "mdi:sprout"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_options = list(STAGES)
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_stage"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def current_option(self) -> str | None:
        state = reported_seed(self.coordinator, self._device_id).get("state")
        return stage_name(state) if type(state) is int else None  # type: ignore[arg-type]

    async def async_select_option(self, option: str) -> None:
        if option not in STAGES:
            raise ValueError("Unknown VSeed stage")
        await self.coordinator.async_publish_shadow_update(
            command(("state",), STAGES.index(option)), device_id=self._device_id, qos=1
        )


class VivosunSeedIrrigationModeSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Choose a stage recipe's irrigation mode: Light-Dependent or Custom Schedule."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:sprinkler-variant"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, phase: int) -> None:
        super().__init__(coordinator)
        if phase not in (1, 2, 3):
            raise ValueError("Unsupported VSeed stage")
        self._device_id = device_id
        self._phase = phase
        self._attr_options = list(PUMP_MODES.values())
        self._attr_name = f"{STAGES[phase]} Irrigation Mode"
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_stage{phase}_pumpMode"

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def current_option(self) -> str | None:
        stored = reported_seed(self.coordinator, self._device_id).get(f"stage{self._phase}")
        return pump_mode_name(stored.get("pumpMode")) if isinstance(stored, dict) else None

    async def async_select_option(self, option: str) -> None:
        code = next((value for value, name in PUMP_MODES.items() if name == option), None)
        if code is None:
            raise ServiceValidationError("Unknown VSeed irrigation mode")
        await self.coordinator.async_publish_shadow_update(
            command((f"stage{self._phase}", "pumpMode"), code), device_id=self._device_id, qos=1
        )


class VivosunCureModeSelect(CoordinatorEntity[VivosunCoordinator], SelectEntity):  # type: ignore[misc]
    """Mode preset selector writing desired plan stage state."""

    _attr_has_entity_name = True
    _attr_name = "Mode"
    _attr_icon = "mdi:tune-variant"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the curing mode select."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_cure_mode"
        self._attr_options = [*_MODE_CONT_IDS, OPTION_STOPPED]

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def current_option(self) -> str | None:
        stage = self._stage()
        if not stage.get("startT") or not self._cure().get("inPlan"):
            return OPTION_STOPPED
        cont_id = stage.get("contId")
        if not isinstance(cont_id, str):
            return None
        return _PREFIX_TO_MODE.get(cont_id.split("+", maxsplit=1)[0])

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        stage = self._stage()
        return {
            "cont_id": stage.get("contId"),
            "start_time": stage.get("startT"),
        }

    async def async_select_option(self, option: str) -> None:
        """Select a curing mode preset."""
        if option not in self._attr_options:
            raise ValueError(f"Unsupported curing mode: {option}")
        await self._publish({"startT": 0})
        if option == OPTION_STOPPED:
            return
        await asyncio.sleep(2)
        await self._publish({"startT": int(time.time()), "contId": _MODE_CONT_IDS[option]})

    def _reported(self, key: str) -> dict[str, object]:
        supported = shadow_slice(self.coordinator, self._device_id, "reported_supported")
        value = supported.get(key)
        return value if isinstance(value, dict) else {}

    def _cure(self) -> dict[str, object]:
        return self._reported("cure")

    def _stage(self) -> dict[str, object]:
        stage = self._reported("plan").get("stage1")
        return stage if isinstance(stage, dict) else {}

    async def _publish(self, payload: dict[str, object]) -> None:
        await self.coordinator.async_publish_shadow_update(
            {"state": {"desired": {"plan": {"stage1": payload}}}},
            device_id=self._device_id,
            qos=1,
        )
