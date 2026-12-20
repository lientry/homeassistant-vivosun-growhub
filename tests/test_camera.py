"""Tests for Vivosun camera platform."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

from discovery_stubs import DiscoveryCoordinatorStub
from homeassistant.components import stream
from homeassistant.components.camera import async_get_stream_source
from homeassistant.const import Platform
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.api import VivosunApiClient
from custom_components.vivosun_growhub.camera import VivosunGrowCamEntity, async_setup_entry
from custom_components.vivosun_growhub.camera_config import camera_ip_error
from custom_components.vivosun_growhub.const import (
    API_DEVICE_LIST_PATH,
    API_GARDEN_LIST_PATH,
    API_LOGIN_PATH,
    CONF_CAMERA_IP,
    CONF_CAMERA_IPS,
    DOMAIN,
)
from custom_components.vivosun_growhub.exceptions import VivosunResponseError
from custom_components.vivosun_growhub.models import DeviceInfo, RuntimeData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest import MonkeyPatch


class _StubCoordinator(DiscoveryCoordinatorStub):
    def __init__(self) -> None:
        self.camera_devices = [
            DeviceInfo(
                device_id="camera-1",
                model='',
                mqtt_route=None,
                name="GrowCam C4",
                online=True,
                scene_id=1001,
                device_type="camera",
                camera_username="abjd",
                camera_password="4kt5em",
            )
        ]


def _second_camera() -> DeviceInfo:
    return DeviceInfo(
        device_id="camera-2",
        model='',
        mqtt_route=None,
        name="GrowCam C4 Tent 2",
        online=True,
        scene_id=1002,
        device_type="camera",
        camera_username="user2",
        camera_password="pass2",
    )


async def test_camera_setup_creates_camera_entity_when_ip_is_configured(
    hass: HomeAssistant,
) -> None:
    coordinator = _StubCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={CONF_CAMERA_IP: "10.0.15.202"})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunGrowCamEntity] = []

    def _add(entities: list[VivosunGrowCamEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert len(added) == 1
    assert added[0].unique_id == "vivosun_growhub_camera-1_camera"
    assert added[0].available is True
    assert await added[0].stream_source() == "rtsp://abjd:4kt5em@10.0.15.202:554/"


async def test_camera_setup_skips_when_ip_not_configured(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunGrowCamEntity] = []

    def _add(entities: list[VivosunGrowCamEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert added == []


async def test_camera_setup_creates_entity_for_each_configured_camera(
    hass: HomeAssistant,
) -> None:
    coordinator = _StubCoordinator()
    coordinator.camera_devices.append(_second_camera())
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="t",
        data={},
        options={
            CONF_CAMERA_IPS: {
                "camera-1": "10.0.15.202",
                "camera-2": "10.0.15.203",
            }
        },
    )
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunGrowCamEntity] = []

    def _add(entities: list[VivosunGrowCamEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert {entity.unique_id for entity in added} == {
        "vivosun_growhub_camera-1_camera",
        "vivosun_growhub_camera-2_camera",
    }
    assert {await entity.stream_source() for entity in added} == {
        "rtsp://abjd:4kt5em@10.0.15.202:554/",
        "rtsp://user2:pass2@10.0.15.203:554/",
    }


async def test_camera_stream_source_quotes_credentials() -> None:
    entity = VivosunGrowCamEntity(
        device=DeviceInfo(
            device_id="camera-1",
            model='',
            mqtt_route=None,
            name="GrowCam C4",
            online=True,
            scene_id=1001,
            device_type="camera",
            camera_username="user:name",
            camera_password="pw@rd/1",
        ),
        camera_ip="10.0.15.202",
    )

    assert await entity.stream_source() == "rtsp://user%3Aname:pw%40rd%2F1@10.0.15.202:554/"


async def test_camera_entity_unavailable_without_credentials() -> None:
    entity = VivosunGrowCamEntity(
        device=DeviceInfo(
            device_id="camera-1",
            model='',
            mqtt_route=None,
            name="GrowCam C4",
            online=True,
            scene_id=1001,
            device_type="camera",
            camera_username=None,
            camera_password=None,
        ),
        camera_ip="10.0.15.202",
    )

    assert entity.available is False
    assert await entity.stream_source() is None


async def test_optional_camera_test_is_limited_to_the_selected_lan_camera(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    check = AsyncMock(side_effect=HomeAssistantError("stream not configured"))
    monkeypatch.setattr(stream, "async_check_stream_client_error", check)
    camera = _second_camera()
    for address in ("127.0.0.1", "169.254.1.1", "8.8.8.8", "::1", "fe80::1"):
        assert await camera_ip_error(hass, camera, address, test=True) == "camera_lan_only"
    for test in (False, True):
        assert await camera_ip_error(hass, camera, "fe80::1%eth0", test=test) == "invalid_ip"
    assert await camera_ip_error(hass, camera, "", test=True) is None
    assert await camera_ip_error(hass, camera, "10.0.0.2", test=False) is None
    missing = DeviceInfo("test", "", None, "GrowCam", True, 1, "camera")
    assert await camera_ip_error(hass, missing, "10.0.0.2", test=True) == "camera_missing_login"
    check.assert_not_awaited()
    assert await camera_ip_error(hass, camera, "fd00::2", test=True) == "camera_test_unavailable"
    check.assert_awaited_once_with(hass, "rtsp://user2:pass2@[fd00::2]:554/")


async def test_camera_ip_change_reloads_with_saved_options(
    hass: HomeAssistant, enable_custom_integrations: None, monkeypatch: MonkeyPatch,
) -> None:
    old_ips = {"camera-1": "192.0.2.10", "camera-2": "192.0.2.11"}
    new_ips = {"camera-1": "192.0.2.20", "camera-2": "192.0.2.21"}
    reconfigured = False

    async def cloud(_method: str, path: str, **_kwargs: object) -> dict[str, object]:
        if path == API_LOGIN_PATH:
            return {"accessToken": "access", "loginToken": "login", "refreshToken": "refresh", "userId": "account"}
        if path == API_GARDEN_LIST_PATH:
            raise VivosunResponseError("Garden inventory unavailable")
        assert path == API_DEVICE_LIST_PATH
        ids = ("camera-2", "camera-1") if reconfigured else ("camera-1", "camera-2")
        return {"deviceGroup": {"GROW": [
            {
                "deviceId": device_id,
                "name": f"GrowCam {device_id}",
                "onlineStatus": 1,
                "setting": {"jf": {
                    "devUser": f"user-{device_id}",
                    "devPass": f"{'new' if reconfigured else 'old'}@{device_id}",
                }},
            }
            for device_id in ids
        ]}}

    monkeypatch.setattr(VivosunApiClient, "_request_json", AsyncMock(side_effect=cloud))
    monkeypatch.setattr("custom_components.vivosun_growhub.PLATFORMS", [Platform.CAMERA])
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"email": "user@example.com", "password": "secret"},
        options={CONF_CAMERA_IPS: old_ips},
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    try:
        registry = er.async_get(hass)
        first = registry.async_get_entity_id("camera", DOMAIN, "vivosun_growhub_camera-1_camera")
        second = registry.async_get_entity_id("camera", DOMAIN, "vivosun_growhub_camera-2_camera")
        assert first is not None
        assert second is not None
        assert await async_get_stream_source(hass, first) == "rtsp://user-camera-1:old%40camera-1@192.0.2.10:554/"
        assert await async_get_stream_source(hass, second) == "rtsp://user-camera-2:old%40camera-2@192.0.2.11:554/"

        reconfigured = True
        form = await hass.config_entries.options.async_init(entry.entry_id)
        form = await hass.config_entries.options.async_configure(form["flow_id"], user_input={})
        check = AsyncMock(side_effect=TimeoutError)
        monkeypatch.setattr(stream, "async_check_stream_client_error", check)
        form = await hass.config_entries.options.async_configure(
            form["flow_id"], user_input={CONF_CAMERA_IP: "10.0.15.202", "test_connection": True},
        )
        assert form["errors"] == {CONF_CAMERA_IP: "camera_unreachable"}
        assert form["data_schema"]({})[CONF_CAMERA_IP] == "10.0.15.202"
        assert entry.options[CONF_CAMERA_IPS] == old_ips
        check.assert_awaited_once_with(hass, "rtsp://user-camera-1:old%40camera-1@10.0.15.202:554/")
        for device_id, ip in new_ips.items():
            assert form["step_id"] == "camera"
            assert form["description_placeholders"]["camera_name"] == f"GrowCam {device_id}"
            form = await hass.config_entries.options.async_configure(
                form["flow_id"], user_input={CONF_CAMERA_IP: ip, "test_connection": False},
            )
        assert check.await_count == 1
        assert form["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()

        assert entry.options[CONF_CAMERA_IPS] == new_ips
        assert await async_get_stream_source(hass, first) == "rtsp://user-camera-1:new%40camera-1@192.0.2.20:554/"
        assert await async_get_stream_source(hass, second) == "rtsp://user-camera-2:new%40camera-2@192.0.2.21:554/"
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
