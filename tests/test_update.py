from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.diagnostics import async_get_config_entry_diagnostics
from custom_components.vivosun_growhub.exceptions import VivosunConnectionError
from custom_components.vivosun_growhub.models import AuthTokens, DeviceInfo, MqttRoute, RuntimeData

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant


@pytest.fixture
async def controller(hass: HomeAssistant) -> AsyncIterator[VivosunCoordinator]:
    assert await async_setup_component(hass, DOMAIN, {})
    entry = MockConfigEntry(domain=DOMAIN, data={}, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    coordinator = VivosunCoordinator(hass, object(), email="test", password="test")
    coordinator._tokens = AuthTokens("access", "login", "refresh", "user")
    coordinator._devices = [DeviceInfo("dev", "VSCTL002", MqttRoute("thing", "topic"), "E25", True, 0, "controller")]
    coordinator._build_topic_maps()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.UPDATE])
    try:
        yield coordinator
    finally:
        await hass.config_entries.async_unload_platforms(entry, [Platform.UPDATE])
        await entry._async_process_on_unload(hass)
        await coordinator.async_shutdown()


async def report(controller: VivosunCoordinator, version: int, installed: str) -> None:
    await controller._handle_mqtt_publish(
        "$aws/things/thing/shadow/get/accepted",
        json.dumps({"version": version, "state": {"reported": {"netVer": installed}}}).encode(), 1,
    )
    await controller.hass.async_block_till_done()


@pytest.mark.parametrize(("installed", "offered", "state"), [
    ("1.3.9", "1.4.9", "on"), ("1.4.9", "1.4.9", "off"), ("1.8.1", "1.8.5", "on"),
    ("1.9.9", "1.10.0", "on"), ("1.10.0", "1.9.9", "unknown"),
    ("1.4.9", None, "unknown"), ("1.4.9", "1.5-beta", "unknown"),
])
async def test_device_firmware_offer(
    hass: HomeAssistant, controller: VivosunCoordinator, installed: str, offered: str | None, state: str,
) -> None:
    request = controller._api._request_json = AsyncMock(return_value={"version": offered, "url": "unused"})
    assert not hass.states.async_all("update")
    await report(controller, 1, installed)
    await report(controller, 2, installed)
    request.assert_awaited_once_with(
        "POST", "/iot/ota/url", headers={"login-token": "login", "access-token": "access"},
        json_body={"deviceId": "dev", "version": installed},
    )
    entity, = hass.states.async_all("update")
    assert entity.state == state
    assert entity.attributes["installed_version"] == installed
    assert entity.attributes["latest_version"] == (offered if state != "unknown" else None)
    assert entity.attributes["supported_features"] == 0
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call("update", "install", {"entity_id": entity.entity_id}, blocking=True)


async def test_firmware_diagnostics_without_capture(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    entry, = hass.config_entries.async_entries(DOMAIN)
    controller._devices.append(DeviceInfo(
        "second-device", "VSCTLE42A", MqttRoute("other-thing", "other-topic"), "E42A", True, 0, "controller",
    ))
    controller._build_topic_maps()
    request = controller._api._request_json = AsyncMock(side_effect=[
        {"version": "1.4.9", "url": "private-image-url"}, {"version": "1.8.5"}, VivosunConnectionError("offline"),
    ])
    await report(controller, 1, "1.3.9")
    await report(controller, 2, "1.3.9")
    await controller._handle_mqtt_publish(
        "$aws/things/other-thing/shadow/get/accepted", b'{"version":1,"state":{"reported":{"netVer":"1.8.5"}}}', 1,
    )
    await hass.async_block_till_done()
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert not result["coordinator"]["support_capture_active"]
    assert not result["coordinator"]["support_capture_enabled"]
    assert [(d["model"], d["installed_version"], d["latest_version"]) for d in result["discovered_devices"]] == [
        ("VSCTL002", "1.3.9", "1.4.9"), ("VSCTLE42A", "1.8.5", "1.8.5"),
    ]
    assert request.await_count == 2
    assert not any(value in json.dumps(result) for value in ("private-image-url", "other-thing", "second-device"))
    await report(controller, 3, "1.4.9")
    result = await async_get_config_entry_diagnostics(hass, entry)
    first, second = result["discovered_devices"]
    assert first["installed_version"] == "1.4.9" and first["latest_version"] is None
    assert second["latest_version"] == "1.8.5"
    assert request.await_count == 3


@pytest.mark.parametrize(("offered", "cached"), [("1.4.9", "1.4.9"), ("1.3.9", None)])
async def test_firmware_refresh_failure(
    hass: HomeAssistant, controller: VivosunCoordinator, offered: str, cached: str | None,
) -> None:
    controller._async_update_data = AsyncMock(return_value={})
    request = controller._api.get_firmware_version = AsyncMock(side_effect=[
        offered, VivosunConnectionError("offline"), "1.3.9",
    ])
    await report(controller, 1, "1.3.9")
    entity, = hass.states.async_all("update")
    now = datetime.now(UTC)
    async_fire_time_changed(hass, now + timedelta(days=1, minutes=1), fire_all=True)
    await hass.async_block_till_done()
    assert request.await_count == 2
    assert hass.states.get(entity.entity_id).attributes["latest_version"] == cached
    entry, = hass.config_entries.async_entries(DOMAIN)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["discovered_devices"][0]["latest_version"] == cached
    async_fire_time_changed(hass, now + timedelta(days=2, minutes=2), fire_all=True)
    await hass.async_block_till_done()
    assert request.await_count == 3
    assert hass.states.get(entity.entity_id).state == "off"


async def test_firmware_change_supersedes_delayed_offer(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    async def delayed(*args: object, **kwargs: object) -> dict[str, str]:
        if request.await_count == 1:
            try:
                await asyncio.Future[None]()
            except asyncio.CancelledError:
                return {"version": "1.8.5"}
        raise VivosunConnectionError("offline")

    request = controller._api._request_json = AsyncMock(side_effect=delayed)
    await report(controller, 1, "1.3.9")
    request.assert_awaited_once()
    await report(controller, 2, "1.4.9")
    assert request.await_count == 2
    entity, = hass.states.async_all("update")
    assert entity.state == "unknown"
    assert entity.attributes["installed_version"] == "1.4.9"
    assert entity.attributes["latest_version"] is None
