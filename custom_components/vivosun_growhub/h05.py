from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from homeassistant.exceptions import ServiceValidationError

from .devices import MODEL_H05
from .entity_helpers import is_entity_available, shadow_slice
from .shadow import ReportedFields

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .coordinator import VivosunCoordinator

MODES = {"manual": 0, "cycle": 1, "auto": 2}


@dataclass
class H05Reports(ReportedFields):
    restore_level: int = 35
    _restore_version: int = -1

    def disconnect(self, shadow_version: int) -> None:
        super().disconnect(shadow_version)
        self._restore_version = max(self._restore_version, self._snapshot)

    def apply(self, version: int, values: Mapping[str, object], *, full: bool) -> dict[str, object]:
        level = values.get("manual_level")
        if type(level) is int and 0 < level <= 100 and (
            version > self._restore_version or (full and version == self._restore_version)
        ):
            self.restore_level = level
            self._restore_version = version

        return super().apply(version, values, full=full)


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
        raise ServiceValidationError("The H05 must be connected and report a supported mode outside a recipe")
    await coordinator.async_publish_shadow_update(
        {"state": {"desired": {"hmdf": settings}}}, device_id=device_id,
    )
