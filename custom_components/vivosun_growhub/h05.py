from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from homeassistant.exceptions import ServiceValidationError

from .devices import MODEL_H05
from .entity_helpers import is_entity_available, shadow_slice

if TYPE_CHECKING:
    from collections.abc import Mapping

    from .coordinator import VivosunCoordinator

MODES = {"manual": 0, "cycle": 1, "auto": 2}


@dataclass(slots=True)
class H05Reports:
    restore_level: int = 35
    _restore_version: int = -1
    _snapshot: int = -1
    _fields: dict[str, tuple[int, object]] = field(default_factory=dict)

    def disconnect(self, shadow_version: int) -> None:
        self._snapshot = max(self._snapshot, shadow_version)
        self._restore_version = max(self._restore_version, self._snapshot)
        self._fields.clear()

    def apply(self, version: int, values: Mapping[str, object], *, full: bool) -> dict[str, object]:
        level = values.get("manual_level")
        if type(level) is int and 0 < level <= 100 and (
            version > self._restore_version or (full and version == self._restore_version)
        ):
            self.restore_level = level
            self._restore_version = version

        if full and version >= self._snapshot:
            self._snapshot = version
            self._fields = {key: item for key, item in self._fields.items() if item[0] > version}
        if version > self._snapshot or (full and version == self._snapshot):
            for key, value in values.items():
                previous = self._fields.get(key)
                if previous is not None and previous[0] >= version:
                    continue
                self._fields[key] = (version, value)
        return {key: value for key, (_, value) in self._fields.items()}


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
