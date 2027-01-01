from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.update import UpdateEntityFeature
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, mock_restore_cache

from custom_components.vivosun_growhub.const import DOMAIN, OPTION_SUPPORT_CAPTURE_ENABLED
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.diagnostics import _without_credentials, async_get_config_entry_diagnostics
from custom_components.vivosun_growhub.exceptions import VivosunConnectionError
from custom_components.vivosun_growhub.models import AuthTokens, DeviceInfo, FirmwareOffer, MqttRoute, RuntimeData
from custom_components.vivosun_growhub.mqtt_client import MQTTError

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


async def report(controller: VivosunCoordinator, version: int, installed: str, *, block: bool = True) -> None:
    await controller._handle_mqtt_publish(
        "$aws/things/thing/shadow/get/accepted",
        json.dumps({"version": version, "state": {"reported": {"netVer": installed}}}).encode(), 1,
    )
    await (controller.hass.async_block_till_done() if block else settle())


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
    assert entity.attributes["supported_features"] == UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    # Offers without a usable download URL (here "unused") can't be installed.
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("update", "install", {"entity_id": entity.entity_id}, blocking=True)


async def test_firmware_diagnostics_without_capture(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    entry, = hass.config_entries.async_entries(DOMAIN)
    controller._devices.append(DeviceInfo(
        "second-device", "VSCTLE42A", MqttRoute("other-thing", "other-topic"), "E42A", True, 0, "controller",
    ))
    controller._build_topic_maps()
    request = controller._api._request_json = AsyncMock(side_effect=[
        {"version": "1.4.9", "url": "http://private-url"}, {"version": "1.8.5"}, VivosunConnectionError("offline"),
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
    assert "firmware_offers" not in result["support_capture"]
    assert [(d["model"], d["installed_version"], d["latest_version"]) for d in result["discovered_devices"]] == [
        ("VSCTL002", "1.3.9", "1.4.9"), ("VSCTLE42A", "1.8.5", "1.8.5"),
    ]
    assert request.await_count == 2
    assert not any(value in json.dumps(result) for value in ("private-url", "other-thing", "second-device"))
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
    request = controller._api.get_firmware_offer = AsyncMock(side_effect=[
        FirmwareOffer(offered, None), VivosunConnectionError("offline"), FirmwareOffer("1.3.9", None),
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


IMAGE = "http://image.example/fw.bin"


def mqtt(controller: VivosunCoordinator, *, subscribe: AsyncMock | None = None) -> MagicMock:
    published = asyncio.Event()
    client = controller._mqtt_client = MagicMock(
        is_connected=True, publish=AsyncMock(side_effect=lambda *args, **kwargs: published.set()),
        disconnect=AsyncMock(), published=published,
    )
    client.subscribe = subscribe or AsyncMock()
    return client


async def offer_update(hass: HomeAssistant, controller: VivosunCoordinator) -> str:
    controller._api._request_json = AsyncMock(return_value={"version": "1.4.9", "url": IMAGE})
    await report(controller, 1, "1.3.9")
    entity, = hass.states.async_all("update")
    assert entity.state == "on"
    return entity.entity_id


async def settle() -> None:
    """Let the install task run; async_block_till_done() would wait for HA's tracked service task."""
    for _ in range(20):
        await asyncio.sleep(0)


async def progress(controller: VivosunCoordinator, data: dict[str, object]) -> None:
    payload = {"msgId": 0, "msgType": 3, "data": data}
    await controller._handle_mqtt_publish("topic/channel/dev", json.dumps(payload).encode(), 1)
    await settle()


def install(hass: HomeAssistant, entity_id: str) -> asyncio.Task[None]:
    # A background task, so async_block_till_done() doesn't wait for the install itself.
    return hass.async_create_background_task(
        hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True), "install",
    )


async def test_install_sends_app_command_and_reports_progress(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    client.subscribe.assert_awaited_once_with([("topic/channel/dev", 1)])
    topic, payload = client.publish.await_args.args
    assert topic == "topic/channel/app"
    assert json.loads(payload) == {"msgId": 0, "msgType": 3, "data": {"ver": "1.4.9", "url": IMAGE}}
    assert hass.states.get(entity_id).attributes["in_progress"] is True
    await progress(controller, {"ver": "1.3.9", "prog": 50})
    state = hass.states.get(entity_id)
    assert state.attributes["in_progress"] is True and state.attributes["update_percentage"] == 50
    await progress(controller, {"ver": "1.4.9", "prog": 100})
    assert not task.done()  # waits for the shadow to confirm the new version
    await report(controller, 2, "1.4.9", block=False)
    await task
    state = hass.states.get(entity_id)
    assert state.state == "off" and state.attributes["installed_version"] == "1.4.9"
    assert state.attributes["in_progress"] is False


async def test_install_fails_when_device_stays_silent(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.INSTALL_START_TIMEOUT", 0.01)
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    with pytest.raises(HomeAssistantError, match="did not start"):
        await hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True)
    state = hass.states.get(entity_id)
    assert state.state == "on" and state.attributes["in_progress"] is False


async def test_install_surfaces_device_error(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    await progress(controller, {"ver": "1.3.9", "prog": 40})
    await progress(controller, {"ver": "1.3.9", "prog": -5})
    with pytest.raises(HomeAssistantError, match="error -5"):
        await task
    assert hass.states.get(entity_id).attributes["in_progress"] is False


async def command_sent(client: MagicMock) -> None:
    """Wait until the install command is published, so reports belong to this attempt."""
    async with asyncio.timeout(1):
        await client.published.wait()


async def send_back_to_back(controller: VivosunCoordinator, *reports: int) -> None:
    """Deliver progress reports without letting the waiter run in between."""
    for prog in reports:
        payload = {"msgId": 0, "msgType": 3, "data": {"ver": "1.3.9", "prog": prog}}
        await controller._handle_mqtt_publish("topic/channel/dev", json.dumps(payload).encode(), 1)


@pytest.mark.parametrize("reports", [(-5, 40), (100, -5)])
async def test_install_keeps_device_error_when_progress_follows(
    hass: HomeAssistant, controller: VivosunCoordinator, reports: tuple[int, ...],
) -> None:
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller)
    task = install(hass, entity_id)
    await command_sent(client)
    await send_back_to_back(controller, *reports)
    with pytest.raises(HomeAssistantError, match="error -5"):
        await task


async def test_late_progress_from_a_finished_attempt_is_ignored(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.INSTALL_FINISH_TIMEOUT", 0.05)
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller)
    task = install(hass, entity_id)
    await command_sent(client)
    await send_back_to_back(controller, 40)
    with pytest.raises(HomeAssistantError, match="did not finish"):
        await task
    await send_back_to_back(controller, 60)  # arrives after the attempt ended
    assert controller.firmware_progress("dev") is None


async def test_install_ignores_redelivered_older_progress(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.VERSION_REPORT_GRACE", 0.05)
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller)
    task = install(hass, entity_id)
    await command_sent(client)
    await send_back_to_back(controller, 100, 40)
    assert controller.firmware_progress("dev") == 100
    # Completion was kept, so it waits for the version report rather than the finish timeout.
    with pytest.raises(HomeAssistantError, match="did not report firmware version"):
        await task


async def test_second_install_is_refused_while_first_resolves_offer(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    mock_restore_cache(hass, [State("update.e25_firmware", "on",
                                    {"installed_version": "1.3.9", "latest_version": "1.4.9"})])
    lookup = asyncio.Event()

    async def delayed(*args: object, **kwargs: object) -> dict[str, str]:
        await lookup.wait()
        return {"version": "1.4.9", "url": IMAGE}

    controller._api._request_json = AsyncMock(side_effect=delayed)
    await report(controller, 1, "1.3.9", block=False)
    client = mqtt(controller)
    first = install(hass, "update.e25_firmware")
    await settle()
    assert hass.states.get("update.e25_firmware").attributes["in_progress"] is True
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("update", "install", {"entity_id": "update.e25_firmware"}, blocking=True)
    lookup.set()
    await settle()
    await progress(controller, {"ver": "1.4.9", "prog": 100})
    await report(controller, 2, "1.4.9", block=False)
    await first
    client.publish.assert_awaited_once()
    await hass.async_block_till_done()


async def test_install_without_progress_subscription_waits_for_version(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.INSTALL_START_TIMEOUT", 0.01)
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller, subscribe=AsyncMock(side_effect=MQTTError("refused")))
    task = install(hass, entity_id)
    await settle()
    client.publish.assert_awaited_once()
    await asyncio.sleep(0.05)
    assert not task.done()  # no start timeout without a progress channel
    await report(controller, 2, "1.4.9", block=False)
    await task
    assert hass.states.get(entity_id).state == "off"


async def test_install_requires_mqtt(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    entity_id = await offer_update(hass, controller)
    controller._mqtt_client = None
    with pytest.raises(HomeAssistantError, match="Could not send"):
        await hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True)
    assert hass.states.get(entity_id).attributes["in_progress"] is False


async def test_install_requires_connected_mqtt(hass: HomeAssistant, controller: VivosunCoordinator) -> None:
    entity_id = await offer_update(hass, controller)
    client = mqtt(controller)
    client.is_connected = False
    with pytest.raises(HomeAssistantError, match="Could not send"):
        await hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True)
    client.publish.assert_not_awaited()
    assert hass.states.get(entity_id).attributes["in_progress"] is False


async def test_install_fails_when_device_does_not_finish(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.INSTALL_FINISH_TIMEOUT", 0.05)
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    await progress(controller, {"ver": "1.3.9", "prog": 40})
    with pytest.raises(HomeAssistantError, match="did not finish"):
        await task
    assert controller.firmware_progress("dev") is None


async def test_install_fails_when_new_version_is_not_reported(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.VERSION_REPORT_GRACE", 0.05)
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    await progress(controller, {"ver": "1.3.9", "prog": 100})
    with pytest.raises(HomeAssistantError, match=r"did not report firmware version 1\.4\.9"):
        await task
    state = hass.states.get(entity_id)
    assert state.state == "on" and state.attributes["in_progress"] is False


async def test_install_resubscribes_progress_after_reconnect(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    reconnected = mqtt(controller)
    await controller._resubscribe_firmware_progress(reconnected)
    reconnected.subscribe.assert_awaited_once_with([("topic/channel/dev", 1)])
    await progress(controller, {"ver": "1.4.9", "prog": 100})
    await report(controller, 2, "1.4.9", block=False)
    await task
    # Finished installs are not resubscribed and leave no progress behind.
    later = mqtt(controller)
    await controller._resubscribe_firmware_progress(later)
    later.subscribe.assert_not_awaited()
    assert controller.firmware_progress("dev") is None


async def test_install_ignores_progress_above_100(
    hass: HomeAssistant, controller: VivosunCoordinator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.update.INSTALL_FINISH_TIMEOUT", 0.05)
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    await progress(controller, {"ver": "1.3.9", "prog": 30})
    await progress(controller, {"ver": "1.3.9", "prog": 101})
    assert controller.firmware_progress("dev") == 30
    with pytest.raises(HomeAssistantError, match="did not finish"):
        await task


async def test_install_is_not_sent_when_firmware_changes_meanwhile(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    entity_id = await offer_update(hass, controller)

    async def update_during_subscribe(*args: object) -> None:
        await report(controller, 2, "1.5.0", block=False)

    client = mqtt(controller, subscribe=AsyncMock(side_effect=update_during_subscribe))
    with pytest.raises(HomeAssistantError, match="installed firmware changed"):
        await hass.services.async_call("update", "install", {"entity_id": entity_id}, blocking=True)
    client.publish.assert_not_awaited()


async def test_install_stops_waiting_when_entity_is_removed(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    entity_id = await offer_update(hass, controller)
    mqtt(controller)
    task = install(hass, entity_id)
    await settle()
    await progress(controller, {"ver": "1.3.9", "prog": 20})
    er.async_get(hass).async_remove(entity_id)
    with pytest.raises(HomeAssistantError, match="entity was removed"):
        await task


async def test_install_resolves_offer_shown_from_before_restart(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    mock_restore_cache(hass, [State("update.e25_firmware", "on",
                                    {"installed_version": "1.3.9", "latest_version": "1.4.9"})])
    lookup = asyncio.Event()
    calls = 0

    async def first_delayed(*args: object, **kwargs: object) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await lookup.wait()
        return {"version": "1.4.9", "url": IMAGE}

    controller._api._request_json = AsyncMock(side_effect=first_delayed)
    await report(controller, 1, "1.3.9", block=False)
    assert hass.states.get("update.e25_firmware").state == "on"
    client = mqtt(controller)
    task = install(hass, "update.e25_firmware")
    await settle()
    assert json.loads(client.publish.await_args.args[1])["data"] == {"ver": "1.4.9", "url": IMAGE}
    await progress(controller, {"ver": "1.4.9", "prog": 100})
    await report(controller, 2, "1.4.9", block=False)
    await task
    lookup.set()
    await hass.async_block_till_done()
    assert hass.states.get("update.e25_firmware").state == "off"


@pytest.mark.parametrize("url", [
    "https://", "https://image.example:abc/fw.bin", "http://[::1/fw.bin", "ftp://image.example/fw.bin", 7,
])
async def test_unusable_download_url_cannot_be_installed(
    hass: HomeAssistant, controller: VivosunCoordinator, url: object,
) -> None:
    controller._api._request_json = AsyncMock(return_value={"version": "1.4.9", "url": url})
    await report(controller, 1, "1.3.9")
    entity, = hass.states.async_all("update")
    assert entity.state == "on"
    with pytest.raises(HomeAssistantError, match="No firmware download"):
        await hass.services.async_call("update", "install", {"entity_id": entity.entity_id}, blocking=True)


@pytest.mark.parametrize(("url", "kept"), [
    ("https://[2001:db8::1]:8443/fw.bin?sig=x", "https://[2001:db8::1]:8443/fw.bin"),
    ("https://image.example:abc/fw.bin", None),
    ("http://[::1/fw.bin", None),
])
def test_diagnostics_url_survives_malformed_input(url: str, kept: str | None) -> None:
    assert _without_credentials(url) == kept


async def test_firmware_offers_in_support_capture_diagnostics(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    entry, = hass.config_entries.async_entries(DOMAIN)
    hass.config_entries.async_update_entry(entry, options={OPTION_SUPPORT_CAPTURE_ENABLED: True})
    controller._api._request_json = AsyncMock(return_value={
        "version": "1.4.9", "url": "https://user:pass@image.example:8443/fw/a.bin?Signature=secret#x",
    })
    await report(controller, 1, "1.3.9")
    result = await async_get_config_entry_diagnostics(hass, entry)
    assert result["support_capture"]["firmware_offers"] == [{
        "device_id": "dev", "model": "VSCTL002", "installed_version": "1.3.9", "latest_version": "1.4.9",
        "url": "https://image.example:8443/fw/a.bin",
    }]
    assert not any(secret in json.dumps(result) for secret in ("Signature", "secret", "user:pass"))


@pytest.mark.parametrize(("before", "state", "latest"), [
    # Same installed version as before the restart: up to date from the first state, no unknown in between.
    (("1.3.9", "1.3.9"), "off", "1.3.9"),
    (("1.3.9", "1.4.9"), "on", "1.4.9"),
    # The device was updated meanwhile: the old offer says nothing about the new version.
    (("1.3.7", "1.3.9"), "unknown", None),
])
async def test_restart_shows_last_offer_until_the_lookup_ends(
    hass: HomeAssistant, controller: VivosunCoordinator, before: tuple[str, str], state: str, latest: str | None,
) -> None:
    mock_restore_cache(hass, [State("update.e25_firmware", "off",
                                    {"installed_version": before[0], "latest_version": before[1]})])
    lookup = asyncio.Event()

    async def delayed(*args: object, **kwargs: object) -> dict[str, str]:
        await lookup.wait()
        return {"version": "1.3.9", "url": IMAGE}

    controller._api._request_json = AsyncMock(side_effect=delayed)
    await report(controller, 1, "1.3.9", block=False)
    entity, = hass.states.async_all("update")
    assert entity.entity_id == "update.e25_firmware"
    assert (entity.state, entity.attributes["latest_version"]) == (state, latest)
    lookup.set()
    await hass.async_block_till_done()
    entity = hass.states.get("update.e25_firmware")
    assert (entity.state, entity.attributes["latest_version"]) == ("off", "1.3.9")


async def test_restart_keeps_last_offer_when_the_lookup_fails(
    hass: HomeAssistant, controller: VivosunCoordinator,
) -> None:
    mock_restore_cache(hass, [State("update.e25_firmware", "off",
                                    {"installed_version": "1.3.9", "latest_version": "1.3.9"})])
    controller._api._request_json = AsyncMock(side_effect=VivosunConnectionError("offline"))
    await report(controller, 1, "1.3.9")
    entity, = hass.states.async_all("update")
    assert (entity.state, entity.attributes["latest_version"]) == ("off", "1.3.9")
