"""A10 single-outlet discovery and reported MQTT behavior."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.api import VivosunApiClient
from custom_components.vivosun_growhub.binary_sensor import async_setup_entry as setup_binary_sensors
from custom_components.vivosun_growhub.climate import async_setup_entry as setup_climate
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.devices import infer_device_type, model_from_client_id
from custom_components.vivosun_growhub.fan import async_setup_entry as setup_fans
from custom_components.vivosun_growhub.humidifier import async_setup_entry as setup_humidifiers
from custom_components.vivosun_growhub.light import async_setup_entry as setup_lights
from custom_components.vivosun_growhub.model_metadata import support_capture_model_metadata
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData
from custom_components.vivosun_growhub.number import async_setup_entry as setup_numbers
from custom_components.vivosun_growhub.ports import A10_PORTS, PORTS_BY_MODEL, build_manual_port_payload
from custom_components.vivosun_growhub.select import async_setup_entry as setup_selects
from custom_components.vivosun_growhub.sensor import async_setup_entry as setup_sensors
from custom_components.vivosun_growhub.switch import async_setup_entry as setup_switches
from tests.test_api import _MockResponse, _MockSession, _valid_tokens

if TYPE_CHECKING:
    import aiohttp
    from homeassistant.core import HomeAssistant

_CLIENT_ID = "vivosun-VSPLUGA10-account-a10"


def test_a10_model_classification_and_metadata() -> None:
    assert infer_device_type("GrowHub A10", "VSPLUGA10") == "outlet"
    assert infer_device_type("GrowHub controller", "VSPLUGA10") == "outlet"
    assert infer_device_type("GrowHub E42A", "VSCTLE42A") == "controller"
    assert infer_device_type("GrowHub A22", "VSPLUGA22") == "outlet"

    metadata = support_capture_model_metadata(_CLIENT_ID)
    assert metadata["default_name"] == "GrowHub A10"
    assert metadata["device_type"] == "outlet"
    assert metadata["model_code"] == "VSPLUGA10"
    assert metadata["comm_mode_list"] == ["MQTT"]
    assert metadata["data_upload_groups"] == []
    assert A10_PORTS == ("plug1",)
    assert PORTS_BY_MODEL["VSPLUGA10"] == ("plug1",)


def _a10_device(scene: object) -> dict[str, object]:
    return {
        "deviceId": "a10-1",
        "clientId": _CLIENT_ID,
        "topicPrefix": "vivosun/topic/a10",
        "name": "GrowHub A10",
        "onlineStatus": 1,
        "scene": scene,
    }


def _a22_device(scene: object) -> dict[str, object]:
    return _a10_device(scene) | {
        "deviceId": "a22-1",
        "clientId": "vivosun-VSPLUGA22-account-a22",
        "topicPrefix": "vivosun/topic/a22",
        "name": "GrowHub A22",
    }


async def _parse_devices(*devices: dict[str, object]) -> tuple[VivosunApiClient, list[DeviceInfo]]:
    payload = {"code": 0, "success": True, "message": "success", "data": {
        "deviceGroup": {"GROW": list(devices)},
    }}
    session = cast("aiohttp.ClientSession", _MockSession(responses=[_MockResponse(status=200, payload=payload)]))
    client = VivosunApiClient(session)
    return client, await client.get_devices(_valid_tokens())


@pytest.mark.parametrize("scene", [None, {"sceneId": 1001}])
async def test_a10_discovery_accepts_scene_or_no_scene_and_disables_point_log(scene: object) -> None:
    client, devices = await _parse_devices(_a10_device(scene))

    assert [(device.device_id, device.device_type, device.scene_id, device.supports_point_log)
            for device in devices] == [("a10-1", "outlet", 1001 if scene is not None else 0, False)]
    assert client.skipped_devices == []
    assert [(device.device_id, device.device_type) for device in client.capture_devices] == [("a10-1", "outlet")]


async def test_a10_no_scene_does_not_relax_other_models() -> None:
    other = _a10_device(None) | {
        "deviceId": "controller-1",
        "clientId": "vivosun-VSCTLE42A-account",
        "name": "GrowHub E42A",
    }
    client, devices = await _parse_devices(_a10_device(None), _a22_device(None), other)

    assert [device.device_id for device in devices] == ["a10-1"]
    assert [device["missing_fields"] for device in client.skipped_devices] == [["sceneId"], ["sceneId"]]


async def _setup(hass: HomeAssistant) -> tuple[object, MockConfigEntry, DeviceInfo]:
    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator

    device = DeviceInfo(
        "a10-1",
        model_from_client_id(_CLIENT_ID),
        MqttRoute(_CLIENT_ID, "vivosun/topic/a10"),
        "GrowHub A10",
        True,
        0,
        "outlet",
        supports_point_log=False,
    )
    coordinator = VivosunCoordinator(hass, cast("aiohttp.ClientSession", object()),
                                    email="offline@example.com", password="unused")
    coordinator._devices = [device]
    coordinator._build_topic_maps()
    coordinator.async_update_listeners = lambda: None
    coordinator._refresh_plan_stages = AsyncMock()
    coordinator.async_publish_shadow_update = AsyncMock()
    coordinator._mqtt_client = type("ConnectedMqtt", (), {"is_connected": True})()
    coordinator.data = coordinator._build_state_snapshot()
    entry = MockConfigEntry(domain=DOMAIN, title="a10", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry_id=entry.entry_id, coordinator=coordinator)
    return coordinator, entry, device


async def test_a10_one_outlet_connectivity_and_no_controller_entities(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.fan.async_get_current_platform", MagicMock)
    monkeypatch.setattr("custom_components.vivosun_growhub.light.async_get_current_platform", MagicMock)
    monkeypatch.setattr("custom_components.vivosun_growhub.select.async_get_current_platform", MagicMock)
    _, entry, _ = await _setup(hass)
    switches: list = []
    await setup_switches(hass, entry, switches.extend)
    assert [(entity.unique_id, entity.name) for entity in switches] == [
        ("vivosun_growhub_a10-1_plug1", "Outlet 1"),
    ]

    for setup in (setup_sensors, setup_lights, setup_fans, setup_selects, setup_climate,
                  setup_humidifiers, setup_numbers):
        added: list = []
        await setup(hass, entry, added.extend)
        assert added == [], setup.__module__

    connected: list = []
    await setup_binary_sensors(hass, entry, connected.extend)
    assert [entity.unique_id for entity in connected] == ["vivosun_growhub_a10-1_connected"]


async def test_a10_mqtt_reported_state_and_guarded_commands(hass: HomeAssistant) -> None:
    coordinator, entry, device = await _setup(hass)
    switches: list = []
    await setup_switches(hass, entry, switches.extend)
    outlet = switches[0]
    update_topic = f"$aws/things/{device.mqtt_route.thing}/shadow/update/accepted"
    get_topic = f"$aws/things/{device.mqtt_route.thing}/shadow/get/accepted"

    async def deliver(document: dict[str, object], topic: str = update_topic) -> None:
        await coordinator._handle_mqtt_publish(topic, json.dumps(document).encode(), 1)

    assert outlet.is_on is None
    assert outlet.available is False
    await deliver({"state": {"desired": {"plug1": {"manu": {"lv": 100}}}}})
    assert outlet.is_on is None
    assert outlet.available is False

    await deliver({"state": {
        "desired": {"plug1": {"manu": {"lv": 100}}},
        "reported": {
            "connected": True,
            "snsExt": {"ch": 0},
            "btDev": {"snsTH": []},
            "plug1": {
                "dev": 0, "mode": 0, "inPlan": 0, "lv": 100,
                "manu": {"lv": 0},
                "cycle": {"tOffset": 0, "onDur": 3000, "offDur": 600},
                "auto": {"tMin": 0, "tMax": 0, "hMin": 0, "hMax": 0},
            },
        },
    }}, get_topic)
    assert outlet.is_on is True
    assert outlet.available is True
    assert outlet.extra_state_attributes == {"accessory_code": 0, "mode_code": 0, "in_plan": 0}

    await deliver({"state": {"reported": {"connected": False}}})
    assert outlet.available is False
    with pytest.raises(HomeAssistantError, match="GrowHub A10 Outlet 1 is unavailable"):
        await outlet.async_turn_on()
    await deliver({"state": {"reported": {"connected": True}}})
    assert outlet.available is True

    await deliver({"state": {"reported": {"plug1": {"lv": 50}}}})
    assert outlet.is_on is None
    assert outlet.available is False
    with pytest.raises(HomeAssistantError, match="GrowHub A10 Outlet 1 has no reported output level"):
        await outlet.async_turn_on()
    await deliver({"state": {"reported": {"plug1": {"lv": 0, "manu": {"lv": 0}}}}})
    assert outlet.is_on is False
    assert outlet.available is True
    await deliver({"state": {"desired": {"plug1": {"manu": {"lv": 100}}}}})
    assert outlet.is_on is False

    await outlet.async_turn_on()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"plug1": {"manu": {"lv": 100}}}}}, device_id="a10-1", qos=1
    )
    coordinator.async_publish_shadow_update.reset_mock()
    await outlet.async_turn_off()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"plug1": {"manu": {"lv": 0}}}}}, device_id="a10-1", qos=1
    )
    assert build_manual_port_payload("plug1", False) == {
        "state": {"desired": {"plug1": {"manu": {"lv": 0}}}},
    }
    coordinator.async_publish_shadow_update.reset_mock()

    for guard in ({"mode": 1, "inPlan": 0}, {"mode": 0, "inPlan": 1}):
        await deliver({"state": {"reported": {"plug1": guard}}})
        assert outlet.is_on is False
        assert outlet.available is True
        with pytest.raises(ServiceValidationError, match="manual mode and no active plan"):
            await outlet.async_turn_on()
        with pytest.raises(ServiceValidationError, match="manual mode and no active plan"):
            await outlet.async_turn_off()
    coordinator.async_publish_shadow_update.assert_not_awaited()

    await deliver({"state": {"reported": {"plug1": {"lv": 100}}}}, "unrelated/topic")
    assert outlet.is_on is False


async def test_a10_never_polls_point_log_even_with_scene(hass: HomeAssistant) -> None:
    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator

    scene = {"sceneId": 1001}
    _, devices = await _parse_devices(_a10_device(scene), _a22_device(scene))
    assert [(device.device_type, device.supports_point_log) for device in devices] == [
        ("outlet", False), ("outlet", True),
    ]
    coordinator = VivosunCoordinator(hass, cast("aiohttp.ClientSession", object()),
                                    email="offline@example.com", password="unused")
    coordinator._all_devices = coordinator._devices = devices
    coordinator._tokens = _valid_tokens()
    coordinator._api.get_point_log = AsyncMock(return_value={})

    await coordinator._refresh_point_log()
    assert coordinator._api.get_point_log.await_count == 1
    assert coordinator._api.get_point_log.await_args.kwargs["device"].device_id == "a22-1"
