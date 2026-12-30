from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, cast

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN
from .entity_helpers import build_device_info
from .exceptions import VivosunApiError

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import VivosunCoordinator
    from .models import Firmware, RuntimeData


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator = cast("RuntimeData", hass.data[DOMAIN][entry.entry_id]).coordinator
    if coordinator is None:
        return
    seen: set[str] = set()

    @callback
    def discover() -> None:
        for device in coordinator.devices:
            key = device.device_id
            if key not in seen and coordinator.firmware_for(key) is not None:
                async_add_entities([VivosunFirmware(entry, coordinator, key)])
                seen.add(key)

    entry.async_on_unload(coordinator.async_add_listener(discover))
    discover()


class VivosunFirmware(UpdateEntity):
    _attr_has_entity_name = True
    _attr_name = "Firmware"
    _attr_should_poll = False
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature(0)

    def __init__(self, entry: ConfigEntry, coordinator: VivosunCoordinator, device_id: str) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._device_id = device_id
        self._attr_device_info = build_device_info(coordinator, device_id)
        self._attr_unique_id = f"{DOMAIN}_{device_id}_firmware"
        self._target: Firmware | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def installed_version(self) -> str | None:
        return self._target.installed if self._target else None

    @property
    def latest_version(self) -> str | None:
        return self._target.latest if self._target else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel)
        self.async_on_remove(self._coordinator.async_add_listener(self._sync))
        self.async_on_remove(async_track_time_interval(self.hass, self._refresh, timedelta(days=1)))
        self._sync()

    @callback
    def _cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    @callback
    def _sync(self) -> None:
        target = self._coordinator.firmware_for(self._device_id)
        if target is not self._target:
            self._target = target
            self.async_write_ha_state()
            self._refresh()

    @callback
    def _refresh(self, now: datetime | None = None) -> None:
        self._cancel()
        if self._target is not None:
            self._task = self._entry.async_create_background_task(
                self.hass, self._check(self._target), "Vivosun firmware check", eager_start=False,
            )

    async def _check(self, target: Firmware) -> None:
        devices = self._coordinator.devices
        position = next((i for i, d in enumerate(devices) if d.device_id == self._device_id), 0)
        if position >= 2:
            await asyncio.sleep((position - 1) * min(1800, 82800 / len(devices)))
            if target is not self._coordinator.firmware_for(self._device_id):
                return
        try:
            latest = await self._coordinator.async_firmware_offer(self._device_id, target.installed)
        except VivosunApiError:
            if target.latest and self.version_is_newer(target.latest, target.installed):
                return
            latest = None
        if asyncio.current_task() is not self._task or target is not self._coordinator.firmware_for(self._device_id):
            return
        if latest and self.version_is_newer(target.installed, latest):
            latest = None
        target.latest = latest
        self.async_write_ha_state()
