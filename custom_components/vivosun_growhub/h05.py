from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.exceptions import ServiceValidationError

from .devices import MODEL_H05
from .entity_helpers import is_entity_available, shadow_slice

if TYPE_CHECKING:
    from .coordinator import VivosunCoordinator

MODES = {"manual": 0, "cycle": 1, "auto": 2}


def writable(coordinator: VivosunCoordinator, device_id: str) -> bool:
    device = coordinator.get_device(device_id)
    state = shadow_slice(coordinator, device_id, "hmdf")
    return (
        device is not None and device.model_token == MODEL_H05
        and is_entity_available(coordinator, device_id)
        and state.get("in_plan") == 0 and state.get("mode") in MODES.values()
    )


async def send(coordinator: VivosunCoordinator, device_id: str, **settings: object) -> None:
    if not writable(coordinator, device_id):
        raise ServiceValidationError("H05 controls require a reported mode outside a recipe")
    await coordinator.async_publish_shadow_update(
        {"state": {"desired": {"hmdf": settings}}}, device_id=device_id,
    )
