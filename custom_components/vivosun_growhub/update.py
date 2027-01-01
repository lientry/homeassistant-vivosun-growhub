from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING, cast

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .entity_helpers import build_device_info
from .exceptions import VivosunApiError
from .mqtt_client import MQTTError

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .coordinator import VivosunCoordinator
    from .models import Firmware, RuntimeData

# Devices report progress right after accepting the command and stay silent when they refuse it,
# so no report within the start timeout means the update never began.
INSTALL_START_TIMEOUT = 60
INSTALL_FINISH_TIMEOUT = 15 * 60
# The final progress report can arrive before the shadow reports the new version.
VERSION_REPORT_GRACE = 60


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


class VivosunFirmware(UpdateEntity, RestoreEntity):
    _attr_has_entity_name = True
    _attr_name = "Firmware"
    _attr_should_poll = False
    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS

    def __init__(self, entry: ConfigEntry, coordinator: VivosunCoordinator, device_id: str) -> None:
        self._entry = entry
        self._coordinator = coordinator
        self._device_id = device_id
        self._attr_device_info = build_device_info(coordinator, device_id)
        self._attr_unique_id = f"{DOMAIN}_{device_id}_firmware"
        self._target: Firmware | None = None
        self._task: asyncio.Task[None] | None = None
        self._changed = asyncio.Event()
        # (installed, latest) from before the restart, shown until the first offer lookup of that version ends;
        # otherwise every start logs an unknown -> up-to-date change.
        self._restored: tuple[str, str] | None = None
        self._checked: Firmware | None = None
        self._removed = False

    @property
    def installed_version(self) -> str | None:
        return self._target.installed if self._target else None

    @property
    def latest_version(self) -> str | None:
        target = self._target
        if target is None:
            return None
        restored = self._restored
        if target.latest is None and target is not self._checked and restored and restored[0] == target.installed:
            return restored[1]
        return target.latest

    @property
    def update_percentage(self) -> int | None:
        progress = self._coordinator.firmware_progress(self._device_id)
        return progress if progress is not None and 0 <= progress <= 100 else None

    async def async_install(self, version: str | None, backup: bool, **kwargs: object) -> None:
        target = self._target
        # Busy before the first await, so a second install call hits Home Assistant's in-progress check;
        # Home Assistant clears the flag on every exit.
        self._attr_in_progress = True
        self.async_write_ha_state()
        shown = self.latest_version
        if target is not None and target.url is None and shown and self.version_is_newer(shown, target.installed):
            # Shown from before a restart or a failed lookup: fetch the download now instead of refusing.
            await self._resolve_offer(target)
        if target is None or target.latest is None or target.url is None or version not in (None, target.latest):
            raise HomeAssistantError("No firmware download is available for this device")
        wanted = target.latest
        try:
            await self._install(target.installed, wanted, target.url)
        finally:
            self._coordinator.end_firmware_install(self._device_id)

    async def _resolve_offer(self, target: Firmware) -> None:
        try:
            offer = await self._coordinator.async_firmware_offer(self._device_id, target.installed)
        except VivosunApiError as err:
            raise HomeAssistantError(f"Could not look up the firmware download: {err}") from err
        if target is not self._coordinator.firmware_for(self._device_id):
            return
        if offer is not None and self.version_is_newer(offer.version, target.installed):
            target.latest, target.url = offer.version, offer.url

    async def _install(self, installed: str, wanted: str, url: str) -> None:
        try:
            progress = await self._coordinator.async_install_firmware(self._device_id, installed, wanted, url)
        except (VivosunApiError, MQTTError) as err:
            raise HomeAssistantError(f"Could not send the firmware update: {err}") from err
        try:
            if progress:
                async with asyncio.timeout(INSTALL_START_TIMEOUT):
                    await self._wait(wanted, lambda p: p is not None)
            async with asyncio.timeout(INSTALL_FINISH_TIMEOUT):
                await self._wait(wanted, lambda p: p is not None and p >= 100)
        except TimeoutError as err:
            stage = "start" if progress and self._coordinator.firmware_progress(self._device_id) is None else "finish"
            raise HomeAssistantError(f"The device did not {stage} the firmware update") from err
        try:
            async with asyncio.timeout(VERSION_REPORT_GRACE):
                await self._wait(wanted, lambda p: False)
        except TimeoutError as err:
            # A complete download followed by a failed flash boots the previous firmware again.
            raise HomeAssistantError(f"The device did not report firmware version {wanted} after updating") from err

    async def _wait(self, wanted: str, reached: Callable[[int | None], bool]) -> None:
        """Wait until `reached(progress)` or the device reports `wanted`; raise on a device error code."""
        while True:
            if self._removed:
                raise HomeAssistantError("The firmware update stopped being tracked because the entity was removed")
            firmware = self._coordinator.firmware_for(self._device_id)
            if firmware is not None and firmware.installed == wanted:
                return
            progress = self._coordinator.firmware_progress(self._device_id)
            if progress is not None and progress < 0:
                raise HomeAssistantError(f"The device reported firmware update error {progress}")
            if reached(progress):
                return
            self._changed.clear()
            await self._changed.wait()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            installed, latest = last.attributes.get("installed_version"), last.attributes.get("latest_version")
            if isinstance(installed, str) and isinstance(latest, str):
                self._restored = (installed, latest)
        self.async_on_remove(self._cancel)
        self.async_on_remove(self._stop_waiting)
        self.async_on_remove(self._coordinator.async_add_listener(self._sync))
        self.async_on_remove(async_track_time_interval(self.hass, self._refresh, timedelta(days=1)))
        self._sync()

    @callback
    def _stop_waiting(self) -> None:
        self._removed = True
        self._changed.set()

    @callback
    def _cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    @callback
    def _sync(self) -> None:
        self._changed.set()
        target = self._coordinator.firmware_for(self._device_id)
        if target is not self._target:
            self._target = target
            self.async_write_ha_state()
            self._refresh()
        elif self._attr_in_progress:
            self.async_write_ha_state()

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
            offer = await self._coordinator.async_firmware_offer(self._device_id, target.installed)
        except VivosunApiError:
            if target.latest and self.version_is_newer(target.latest, target.installed):
                return
            offer = None
        else:
            # A failed lookup keeps showing the version from before the restart, like a cached offer.
            self._checked = target
        if asyncio.current_task() is not self._task or target is not self._coordinator.firmware_for(self._device_id):
            return
        if offer and self.version_is_newer(target.installed, offer.version):
            offer = None
        target.latest = offer.version if offer else None
        target.url = offer.url if offer else None
        self.async_write_ha_state()
