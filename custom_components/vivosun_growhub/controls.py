"""Controller terminal eligibility and operation modes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from homeassistant.exceptions import ServiceValidationError

from .const import DFAN_AUTO_MODE, MODE_AUTO, MODE_CYCLE, MODE_MANUAL
from .devices import MODEL_E25, MODEL_E42, MODEL_E42A, MODEL_E42AP, MODEL_VGROW, MODEL_X42

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .coordinator import VivosunCoordinator
    from .models import DeviceInfo

Control = Literal["light", "cFan", "dFan"]

_PROGRAM_MODELS = frozenset({MODEL_E42, MODEL_E25, MODEL_E42A, MODEL_E42AP, MODEL_VGROW, MODEL_X42})
_MANUAL_CYCLE = {"manual": MODE_MANUAL, "cycle": MODE_CYCLE}
_DUCT_LEGACY = {"manual": MODE_MANUAL, "auto": MODE_AUTO}
_DUCT_PROGRAM = {"manual": MODE_MANUAL, "auto": DFAN_AUTO_MODE, "cycle": MODE_CYCLE}

# VSCTL002 Port1 metadata: one selected accessory may expose two terminals.
E25_TERMINALS: dict[int, frozenset[Control]] = {
    2: frozenset({"light", "cFan"}),
    4: frozenset({"cFan"}),
    5: frozenset({"dFan"}),
}


def selected_controls(device: DeviceInfo, selection: int | None) -> frozenset[Control]:
    """Keep other controller models' existing controls; E25 needs reported proof."""
    if device.mqtt_route is None or device.device_type != "controller":
        return frozenset()
    if device.model_token == MODEL_E25:
        return E25_TERMINALS.get(selection, frozenset()) if type(selection) is int else frozenset()
    return frozenset({"light", "cFan", "dFan"})


def control_is_selected(coordinator: VivosunCoordinator, device_id: str, control: Control) -> bool:
    """Retain other controllers' behavior while gating exact E25 terminals."""
    device = coordinator.get_device(device_id)
    if device is None or device.mqtt_route is None or device.device_type != "controller":
        return False
    if device.model_token != MODEL_E25:
        return True
    return control in coordinator.selected_controls(device_id)


def controller_modes(device: DeviceInfo | None, control: Control) -> Mapping[str, int]:
    if device is None or device.device_type != "controller" or device.model_token not in _PROGRAM_MODELS:
        return {}
    if control == "dFan" and device.model_token == MODEL_E42:
        return _DUCT_LEGACY
    return _DUCT_PROGRAM if control == "dFan" else _MANUAL_CYCLE


def selected_modes(coordinator: VivosunCoordinator, device_id: str, control: Control) -> Mapping[str, int]:
    if not control_is_selected(coordinator, device_id, control):
        return {}
    return controller_modes(coordinator.get_device(device_id), control)


def duct_preset_mode(coordinator: VivosunCoordinator, device_id: str, projected: object) -> str | None:
    device = coordinator.get_device(device_id)
    if device is not None and device.model_token == MODEL_X42:
        projected = coordinator.reported_operation_mode(device_id, "dFan")
    return mode_name(controller_modes(device, "dFan"), projected)


def mode_name(modes: Mapping[str, int], value: object) -> str | None:
    return next((name for name, code in modes.items() if type(value) is int and value == code), None)


def require_selected_control(coordinator: VivosunCoordinator, device_id: str, control: Control) -> None:
    """Block direct entity service calls for deselected or unconfigured E25 terminals."""
    if not control_is_selected(coordinator, device_id, control):
        raise ServiceValidationError(f"{control} is not selected on this controller")


def require_normal_preset(coordinator: VivosunCoordinator, device_id: str) -> None:
    device = coordinator.get_device(device_id)
    if device is not None and device.model_token == MODEL_X42:
        active = coordinator.x42_ai_active(device_id)
        if active is True:
            raise ServiceValidationError("Turn off AI mode before selecting a normal preset")
        if active is None:
            raise ServiceValidationError("AI mode must be confirmed off before selecting a normal preset")
