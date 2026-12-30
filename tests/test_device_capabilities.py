from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.climate.const import HVACAction
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.climate import VivosunHeaterClimateEntity
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.devices import normalize_climate
from custom_components.vivosun_growhub.entity_helpers import sensor_slice, shadow_slice
from custom_components.vivosun_growhub.exceptions import VivosunAuthError, VivosunResponseError
from custom_components.vivosun_growhub.gardens import GardenInventory
from custom_components.vivosun_growhub.models import AuthTokens, RuntimeData
from custom_components.vivosun_growhub.sensor import async_setup_entry

if TYPE_CHECKING:
    from homeassistant.components.sensor import SensorEntity
    from homeassistant.core import HomeAssistant


_INSIDE = ("inTemp", "inHumi", "inVpd")
_OUTSIDE = ("outTemp", "outHumi", "outVpd")
_PROBE = ("pTemp", "pHumi", "pVpd")
_CONTROLLER = (*_INSIDE, *_OUTSIDE, "coreTemp", "rssi")


@pytest.mark.parametrize(("model", "display_name", "expected_type", "channels"), [
    pytest.param("VSPLUGA10", "GrowHub controller", "outlet", (), id="a10-model-beats-controller-name"),
    pytest.param("vspluga22", "GrowHub controller", "outlet", _PROBE, id="a22-model-beats-controller-name"),
    pytest.param("VSACA08", "GrowHub controller", "air_conditioner", _PROBE, id="c08-model-beats-controller-name"),
    pytest.param(
        "VSSBS40", "GrowHub controller", "vseed",
        ("rTemp", "hTemp", *_PROBE, "seed_current_light_intensity", "seed_current_fan_level",
         "seed_irrigation_mode"),
        id="s40-model-beats-controller-name",
    ),
    ("VSCTL001", "Device", "controller", _CONTROLLER),
    ("VSCTL002", "Device", "controller", ("coreTemp", "rssi", "ctrlTyp")),
    ("VSCTLE42A", "Device", "controller", _CONTROLLER),
    ("VSCTLE42AP", "Device", "controller",
     (*_CONTROLLER, "pCo2", "pLgt", "pLgt_relative", "sgsaDev", "sgsbDev", "sgscDev", "sgsdDev", "sgseDev", "sgslDev")),
    ("VSCTLY18", "Device", "controller", (*_CONTROLLER, "waterLv", "waterT")),
    ("VSDRYD12", "Device", "dehumidifier", _PROBE),
    ("VSHMD", "Humidifier", "humidifier", (*_PROBE, "waterLv", "coreTemp")),
    ("VSHUMH09", "Device", "humidifier", (*_PROBE, "waterLv", "coreTemp")),
    ("VSHT", "Heater", "heater", _PROBE),
    ("VSHTW70", "Heater", "heater", (*_PROBE, "heat.lv")),
    ("VSHTW72", "Heater", "heater", (*_PROBE, "heat.lv")),
    ("VSHTW70", "GrowHub heater", "heater", (*_PROBE, "heat.lv")),
    ("vshtw72", "Tent controller", "heater", (*_PROBE, "heat.lv")),
    ("VSHUMH05", "H05", "humidifier", (*_PROBE, "coreTemp", "hmdf.lv")),
    ("VSCBC80", "Device", "curing_box", (*_OUTSIDE, *_PROBE, "coreTemp", "rssi")),
    ("OTHER", "Dehumidifier", "dehumidifier", _PROBE),
    ("OTHER", "AeroStream", "humidifier", (*_PROBE, "waterLv", "coreTemp")),
    ("OTHER", "AeroFlux", "heater", _PROBE),
    ("OTHER-camera", "Device", "camera", ()),
    ("OTHER-controller", "Device", "controller", _CONTROLLER),
    pytest.param("VSHUMH09", "GrowHub controller", "controller", _CONTROLLER, id="legacy-controller-name-priority"),
    pytest.param("VSCBC80", "Camera", "camera", (), id="legacy-camera-name-priority"),
    ("VSACA99", "Device", "unknown", ()),
    ("VSSBS41", "Device", "unknown", ()),
])
@pytest.mark.parametrize("group", [None, 99999, 6], ids=["missing-group", "unknown-group", "conflicting-group"])
async def test_discovered_sensor_contract(
    hass: HomeAssistant, model: str, display_name: str, expected_type: str,
    channels: tuple[str, ...], group: int | None,
) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    raw: dict[str, object] = {
        "deviceId": "dev", "name": display_name, "clientId": f"synthetic-{model}-1",
        "topicPrefix": "synthetic/topic", "onlineStatus": 1, "scene": {"sceneId": 12},
    }
    if group is not None:
        raw["deviceGroupId"] = group
    device = coordinator._api._parse_device_entry(raw, category_key="GROW", index=0)
    assert device is not None
    assert device.device_type == expected_type
    assert (device.mqtt_route is None) == (expected_type == "camera")
    coordinator._all_devices = [device]
    coordinator._devices, coordinator._camera_devices = coordinator._select_devices([device])
    coordinator._build_topic_maps()
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    assert sorted(entity.unique_id for entity in added) == sorted(f"vivosun_growhub_dev_{key}" for key in channels)
    if model in ("VSCTL001", "VSCTLE42A", "VSCTLE42AP"):
        by_id = {entity.unique_id: entity.name for entity in added}
        assert {key: by_id[f"vivosun_growhub_dev_{key}"] for key in (*_INSIDE, *_OUTSIDE)} == {
            "inTemp": "Probe Temperature",
            "inHumi": "Probe Humidity",
            "inVpd": "Probe VPD",
            "outTemp": "Built-in Temperature",
            "outHumi": "Built-in Humidity",
            "outVpd": "Built-in VPD",
        }
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("model", "key", "levels"), [
    ("VSHTW72", "heat.lv", [0, 26, 30, 0]),
    ("VSHTW70", "heat.lv", [20, 0]),
    ("VSHUMH05", "hmdf.lv", [0, 40, 0]),
])
async def test_recipe_output_requires_current_rest_samples(
    hass: HomeAssistant, model: str, key: str, levels: list[int],
) -> None:
    coordinator = VivosunCoordinator(hass, object(), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "dev", "name": model, "clientId": f"synthetic-{model}-1",
        "topicPrefix": "test/1", "onlineStatus": 1, "scene": {"sceneId": 12},
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
    coordinator._shadow_states["dev"] = {
        "heat": {"state": 1, "level": 80}, "hmdf": {"in_plan": 1, "level": 100},
    }
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    output = next(entity for entity in added if entity.unique_id == f"vivosun_growhub_dev_{key}")
    heater = VivosunHeaterClimateEntity(coordinator, entry, "dev") if key == "heat.lv" else None
    request = coordinator._api._request_json = AsyncMock()
    now = int(datetime.now(tz=UTC).timestamp())

    async def poll(*rows: dict[str, object]) -> None:
        request.return_value = {"iotDataLogList": list(rows)}
        await coordinator._refresh_point_log()
        coordinator.data = coordinator._build_state_snapshot()

    try:
        for i, level in enumerate(levels):
            await poll({"time": now - 60 + i, key: level}, {"time": now - 100, key: 99})
            assert output.available and output.native_value == level and output.native_unit_of_measurement == "%"
            if heater:
                assert heater.hvac_action == (HVACAction.HEATING if level else HVACAction.IDLE)
        await poll({"time": now - 120, key: 90})
        assert output.native_value == 0
        await poll({"time": now - 20, key: 30})
        with patch("custom_components.vivosun_growhub.coordinator.datetime") as clock:
            clock.now.return_value = datetime.fromtimestamp(now + 181, tz=UTC)
            coordinator.data = coordinator._build_state_snapshot()
            assert not output.available and output.native_value is None
            if heater:
                assert heater.hvac_action is None
        for i, rows in enumerate(([], [{"time": now - 15}], [{key: 30}], [{"time": now + 60, key: 30}],
                                  [{"time": now - 9, key: True}], [{"time": now - 7, key: 101}],
                                  [{"time": now - 5, key: -1}])):
            stamp = now - 18 + 2 * i
            await poll({"time": stamp, key: 30})
            assert output.native_value == 30
            await poll(*rows)
            assert not output.available and output.native_value is None
            if heater:
                assert heater.hvac_action is None
        await poll({"time": now, key: 30, "pTemp": 2110})
        request.side_effect = VivosunResponseError("unavailable")
        await poll()
        assert not output.available and sensor_slice(coordinator, "dev")["pTemp"] == 2110
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("transport", ["rest", "mqtt"])
@pytest.mark.parametrize(("model", "expected"), [
    ("VSCTL001", {"probe_temperature": 2100, "built_in_temperature": 1800}),
    ("VSCTLE42A", {"probe_temperature": 2100, "built_in_temperature": 1800}),
    ("VSCTLE42AP", {"probe_temperature": 2400, "built_in_temperature": 2000}),
])
def test_model_specific_climate_decoder_uses_canonical_roles(
    transport: str, model: str, expected: dict[str, int],
) -> None:
    wire = {"inTemp": 2100, "outTemp": 1800, "pTemp": 2400, "bTemp": 2000}
    assert normalize_climate(model, wire, transport=transport) == expected


@pytest.mark.parametrize("name", ["AeroLab THB1", "Tent Sensor"])
async def test_thb1_inventory_point_log_and_availability_without_mqtt(hass: HomeAssistant, name: str) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    raw = {
        "deviceId": "thb1-real-id", "hwId": "opaque-hardware-id", "name": name,
        "deviceGroupId": 6, "clientId": "", "topicPrefix": "",
        "scene": {"sceneId": 17, "sceneGroupId": 1, "sceneName": "Tent"},
    }
    device = coordinator._api._parse_device_entry(raw, category_key="GROW", index=3)
    assert device is not None
    assert (device.device_id, device.model_token, device.device_type, device.scene_id) == (
        "thb1-real-id", "VSTHB1", "aerolab", 17,
    )
    assert device.device_group_id == 6 and device.supports_point_log
    assert device.mqtt_route is None and not device.online
    assert not coordinator._api.capture_devices
    unknown = coordinator._api._parse_device_entry({**raw, "deviceGroupId": 99}, category_key="GROW", index=4)
    assert unknown is not None
    assert unknown.model_token != "VSTHB1" and not unknown.supports_point_log
    assert unknown.mqtt_route is None

    coordinator._all_devices = coordinator._devices = [device]
    coordinator._build_topic_maps()
    assert coordinator._mqtt_primary() is None
    assert not coordinator._thing_to_device_id and not coordinator._channel_topic_to_device_id
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    entities = {entity.unique_id.removeprefix("vivosun_growhub_thb1-real-id_"): entity for entity in added}
    expected = {
        "pTemp": ("Probe Temperature", 24.12, "°C"),
        "pHumi": ("Probe Humidity", 62.34, "%"),
        "pVpd": ("Probe VPD", 1.12, "kPa"),
        "bTemp": ("Built-in Temperature", 20.25, "°C"),
        "bHumi": ("Built-in Humidity", 51.01, "%"),
        "bVpd": ("Built-in VPD", 0.95, "kPa"),
        "bat": ("Battery Raw", 400, None),
        "brssi": ("Bluetooth Signal Strength", -50, "dBm"),
    }
    assert set(entities) == set(expected)
    assert not any(entity.available for entity in entities.values())
    now = int(datetime.now(tz=UTC).timestamp())
    current = {
        "time": now - 10, "pTemp": 2412, "pHumi": 6234, "pVpd": 112,
        "bTemp": 2025, "bHumi": 5101, "bVpd": 95, "bat": 400, "rssi": -50,
    }
    request = AsyncMock(return_value={
        "iotDataLogList": [
            current, {"time": now - 20, "pTemp": 1000}, {"time": now + 60, "pTemp": 5000}, None,
        ],
    })
    coordinator._api._request_json = request
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert request.call_args.kwargs["json_body"]["deviceId"] == "thb1-real-id"
    assert request.call_args.kwargs["json_body"]["sceneId"] == 17
    assert not coordinator.is_mqtt_connected
    for key, reading in expected.items():
        entity = entities[key]
        assert (entity.name, entity.native_value, entity.native_unit_of_measurement) == reading
        assert entity.available
        assert entity.device_info.identifiers == {(DOMAIN, "thb1-real-id")}

    renamed = coordinator._api._parse_device_entry({**raw, "name": "New Name"}, category_key="GROW", index=3)
    assert renamed is not None
    await coordinator._accept_inventory(
        GardenInventory(()), [renamed], coordinator._inventory_generation, capture_devices=[],
    )
    assert coordinator._mqtt_primary() is None
    assert len(added) == len(expected)
    assert all(entity.available for entity in entities.values())
    assert coordinator.get_device(device.device_id) == renamed
    device = renamed

    request.return_value = {"iotDataLogList": [{"time": now - 5, "bTemp": 2099, "pTemp": -6666}]}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert entities["bTemp"].available and entities["bTemp"].native_value == 20.99
    assert all(not entity.available for key, entity in entities.items() if key != "bTemp")

    request.return_value = {"iotDataLogList": [{"time": now - 5, "bTemp": 2500, "bHumi": 6000}]}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert entities["bTemp"].native_value == 20.99 and not entities["bVpd"].available
    request.return_value = {"iotDataLogList": [{"time": now - 4, "bTemp": 2500, "bHumi": 6000}]}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert entities["bVpd"].native_value == 1.27
    assert entities["bVpd"].extra_state_attributes == {"quantity": "vpd", "source": "computed"}

    current = {**current, "time": now - 3}
    request.return_value = {"iotDataLogList": [current]}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert entities["pTemp"].available
    coordinator._sensor_states[device.device_id]["sample_time"] = now - 301
    coordinator.data = coordinator._build_state_snapshot()
    assert not any(entity.available for entity in entities.values())

    for rows in ([{"time": now - 301, "bTemp": 2200}], [], [{"bTemp": 2200}]):
        request.return_value = {"iotDataLogList": [current]}
        await coordinator._refresh_point_log()
        request.return_value = {"iotDataLogList": rows}
        await coordinator._refresh_point_log()
        coordinator.data = coordinator._build_state_snapshot()
        assert not any(entity.available for entity in entities.values())
    request.return_value = {"iotDataLogList": [current]}
    await coordinator._refresh_point_log()
    request.side_effect = VivosunResponseError("unavailable")
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert not any(entity.available for entity in entities.values())

    request.side_effect = None
    request.return_value = {"iotDataLogList": [current]}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert entities["pTemp"].available
    moved = replace(device, scene_id=18)
    await coordinator._accept_inventory(
        GardenInventory(()), [moved], coordinator._inventory_generation, capture_devices=[],
    )
    assert not any(entity.available for entity in entities.values())
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert request.call_args.kwargs["json_body"]["sceneId"] == 18
    assert entities["pTemp"].available
    await coordinator._accept_inventory(GardenInventory(()), [], coordinator._inventory_generation, capture_devices=[])
    assert not any(entity.available for entity in entities.values())
    calls = request.call_count
    await coordinator._refresh_point_log()
    assert request.call_count == calls
    await coordinator.async_shutdown()


async def test_thb1_late_cached_poll_does_not_reverse_current_sample(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "thb1", "name": "AeroLab THB1", "deviceGroupId": 6,
        "scene": {"sceneId": 17},
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    request = AsyncMock()
    coordinator._api._request_json = request
    now = int(datetime.now(tz=UTC).timestamp())

    async def poll(row: dict[str, int]) -> None:
        request.return_value = {"iotDataLogList": [row]}
        await coordinator._refresh_point_log()
        coordinator.data = coordinator._build_state_snapshot()

    await poll({"time": now - 10, "pTemp": 2412, "pHumi": 6234})
    assert sensor_slice(coordinator, device.device_id)["probe_temperature"] == 2412
    await poll({"time": now - 20, "pTemp": 1000})
    readings = sensor_slice(coordinator, device.device_id)
    assert readings["probe_temperature"] == 2412
    assert readings["probe_humidity"] == 6234
    assert readings["sample_time"] == now - 10

    await poll({"time": now - 5, "pTemp": 2500})
    readings = sensor_slice(coordinator, device.device_id)
    assert readings["probe_temperature"] == 2500
    assert readings["probe_humidity"] is None
    assert readings["sample_time"] == now - 5

    await coordinator._accept_inventory(GardenInventory(()), [replace(device, scene_id=18)],
                                        coordinator._inventory_generation, capture_devices=[])
    assert not sensor_slice(coordinator, device.device_id)
    await poll({"time": now - 20, "pTemp": 1000})
    assert sensor_slice(coordinator, device.device_id)["probe_temperature"] == 1000
    await coordinator.async_shutdown()


async def test_thb1_point_log_recovers_expired_rest_auth(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "thb1", "name": "Tent Sensor", "deviceGroupId": 6, "scene": {"sceneId": 17},
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._tokens = AuthTokens("expired", "b", "c", "d")
    login = AsyncMock(return_value=replace(coordinator._tokens, access_token="fresh"))
    coordinator._api.login = login
    now = int(datetime.now(tz=UTC).timestamp())
    request = AsyncMock(side_effect=[
        VivosunAuthError("expired"), {"iotDataLogList": [{"time": now, "pTemp": 2412}]},
    ])
    coordinator._api._request_json = request
    try:
        await coordinator._refresh_point_log()
        coordinator.data = coordinator._build_state_snapshot()
        assert sensor_slice(coordinator, "thb1")["probe_temperature"] == 2412
        login.assert_awaited_once()
        assert request.await_count == 2
        assert coordinator._mqtt_primary() is None
    finally:
        await coordinator.async_shutdown()


async def test_overlapping_point_log_refresh_does_not_reverse_thb1_sample(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "thb1", "name": "Tent Sensor", "deviceGroupId": 6, "scene": {"sceneId": 17},
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [replace(device, device_id="earlier"), device]
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    started, resume = asyncio.Event(), asyncio.Event()
    old_end = 1_800_000_000
    new_stamp = old_end + 19
    attempts = 0

    async def request(*_args: object, json_body: dict[str, object], **_kwargs: object) -> dict[str, object]:
        nonlocal attempts
        if json_body["deviceId"] == "earlier":
            if not started.is_set():
                started.set()
                await resume.wait()
            return {"iotDataLogList": []}
        attempts += 1
        row = {"time": new_stamp, "pTemp": 2412} if attempts == 1 else {"time": old_end - 10, "pTemp": 1000}
        return {"iotDataLogList": [row]}

    coordinator._api._request_json = AsyncMock(side_effect=request)
    with patch("custom_components.vivosun_growhub.coordinator.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromtimestamp(old_end, tz=UTC)
        earlier = asyncio.create_task(coordinator._refresh_point_log())
        try:
            await started.wait()
            clock.now.return_value = datetime.fromtimestamp(old_end + 20, tz=UTC)
            await coordinator._refresh_point_log()
            resume.set()
            await earlier
            coordinator.data = coordinator._build_state_snapshot()
            readings = sensor_slice(coordinator, "thb1")
            assert readings["sample_time"] == new_stamp
            assert readings["probe_temperature"] == 2412
        finally:
            resume.set()
            await earlier
            await coordinator.async_shutdown()


async def test_e42a_plus_reported_ports_and_s04_are_model_scoped_and_fresh(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    raw = {"deviceId": "dev", "name": "E42A+", "clientId": "synthetic-VSCTLE42AP-1",
           "topicPrefix": "synthetic/topic", "scene": {"sceneId": 12}, "deviceGroupId": 16}
    device = coordinator._api._parse_device_entry(raw, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._build_topic_maps()
    mqtt = MagicMock(is_connected=True)
    mqtt.disconnect = AsyncMock()
    mqtt.publish = AsyncMock()
    coordinator._mqtt_client = mqtt
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    entities = {entity.unique_id.removeprefix("vivosun_growhub_dev_"): entity for entity in added}
    ports = ("sgsaDev", "sgsbDev", "sgscDev", "sgsdDev", "sgseDev", "sgslDev")
    assert all(not entities[key].available for key in (*ports, "pCo2", "pLgt"))
    assert "ctrlTyp" not in entities
    now = int(datetime.now(tz=UTC).timestamp())

    async def report(suffix: str, version: int, state: dict[str, object],
                     stamps: dict[str, int] | None = None, *, token: str | None = None) -> None:
        body = {"version": version, "state": state,
                "metadata": {"reported": {key: {"timestamp": stamp} for key, stamp in (stamps or {}).items()}}}
        document = {"current": body} if suffix == "update/documents" else body
        if token is not None:
            document["clientToken"] = token
        await coordinator._handle_mqtt_publish(
            f"$aws/things/synthetic-VSCTLE42AP-1/shadow/{suffix}", json.dumps(document).encode(), 1,
        )

    raw_report = {
        "connected": 1, "sgsaDev": 0, "sgsbDev": 2, "sgscDev": 5, "sgsdDev": 11,
        "sgseDev": 1, "sgslDev": 12, "portMod": 0, "pCo2": 867, "pLgt": 3072,
    }
    await report("get/accepted", 10, {"reported": raw_report}, {"pCo2": now - 10, "pLgt": now - 10})
    assert [entities[key].native_value for key in ports] == [
        "Not Connected", "Light", "Duct Fan", "Circulation Fan", "Unknown (1)", "Unknown (12)",
    ]
    assert all(entities[key].available for key in ports)
    assert entities["pCo2"].native_value == 867 and entities["pCo2"].native_unit_of_measurement == "ppm"
    assert entities["pLgt"].native_value == 3072 and entities["pLgt"].native_unit_of_measurement is None
    relative = entities["pLgt_relative"]
    assert relative.native_value == 25 and relative.native_unit_of_measurement == "%"
    assert entities["pCo2"].available and entities["pLgt"].available
    assert entities["sgsaDev"].name == "Port A Device"
    assert entities["sgslDev"].name == "Light Port Device"

    await report("update/accepted", 11, {"desired": {"sgsaDev": 5, "pCo2": 1500}})
    await report("get/accepted", 9, {"reported": {"sgsaDev": 11, "pCo2": 1400}},
                 {"pCo2": now - 20})
    assert entities["sgsaDev"].native_value == "Not Connected"
    assert entities["pCo2"].native_value == 867

    await report("update/accepted", 12, {"reported": {"sgsaDev": 2, "sgsbDev": {"dev": 2}, "pCo2": -6666}},
                 {"pCo2": now - 5})
    assert entities["sgsaDev"].native_value == "Light"
    assert not entities["sgsbDev"].available and not entities["pCo2"].available
    assert entities["pLgt"].native_value == 3072
    await report("update/accepted", 13, {"reported": {"pCo2": 901, "pLgt": 100}},
                 {"pCo2": now - 20, "pLgt": now - 301})
    assert not entities["pCo2"].available
    assert entities["pLgt"].native_value == 3072
    await report("update/documents", 14, {"reported": {"sgsaDev": 5, "pLgt": 4096, "pCo2": 901}},
                 {"pLgt": now - 2})
    assert entities["sgsaDev"].native_value == "Duct Fan"
    assert all(not entities[key].available for key in (*ports[1:], "pCo2"))
    assert entities["pLgt"].native_value == 4096
    assert relative.native_value == 0
    await report("update/accepted", 15, {"reported": {"connected": 0}})
    await coordinator._handle_mqtt_publish("synthetic/topic/channel/app", b'{"pTemp":2100}', 1)
    assert all(not entities[key].available for key in (*ports, "pCo2", "pLgt"))

    await report("update/accepted", 16, {"reported": {"sgsaDev": 5, "pCo2": 900, "pLgt": 0}},
                 {"pCo2": now, "pLgt": now})
    assert entities["sgsaDev"].available and entities["pCo2"].available
    assert entities["pLgt"].native_value == 0
    assert relative.native_value == 100
    stamps = {"sgsaDev": now, "pCo2": now, "pLgt": now}
    await report("update/accepted", 17, {"reported": {"sgsaDev": 5, "pLgt": 3072}}, stamps)
    await report("get/accepted", 18, {"reported": {**raw_report, "sgsaDev": 11, "pLgt": 2048}}, stamps)
    assert entities["sgsaDev"].native_value == "Circulation Fan"
    assert relative.native_value == 50
    for stale_version in (18, 17):
        await report("get/accepted", stale_version, {"reported": {**raw_report, "sgsaDev": 2, "pLgt": 4096}}, stamps)
        assert entities["sgsaDev"].native_value == "Circulation Fan"
        assert relative.native_value == 50
    await coordinator._disconnect_mqtt_client()
    coordinator._mqtt_client = mqtt
    coordinator.data = coordinator._build_state_snapshot()
    assert all(not entities[key].available for key in (*ports, "pCo2", "pLgt"))
    await report("get/accepted", 18, {"reported": raw_report}, {"pCo2": now, "pLgt": now})
    assert not entities["sgsaDev"].available
    await coordinator._async_request_shadow_refresh(device.device_id)
    token = json.loads(mqtt.publish.call_args.args[1])["clientToken"]
    await report("get/accepted", 18, {"reported": raw_report}, {"pCo2": now - 301, "pLgt": now - 301}, token=token)
    assert entities["sgsaDev"].available
    assert not entities["pCo2"].available and not entities["pLgt"].available
    assert not relative.available
    await coordinator.async_shutdown()


async def test_e25_port_displays_only_accepted_selection(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "e25", "name": "E25", "clientId": "synthetic-VSCTL002-1",
        "topicPrefix": "synthetic/e25", "scene": {"sceneId": 12}, "onlineStatus": 1,
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._devices = [device]
    coordinator._build_topic_maps()
    mqtt = MagicMock(is_connected=True, disconnect=AsyncMock())
    coordinator._mqtt_client = mqtt
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)

    async def report(version: int, kind: str, selection: int) -> None:
        await coordinator._handle_mqtt_publish(
            "$aws/things/synthetic-VSCTL002-1/shadow/get/accepted",
            json.dumps({"version": version, "state": {kind: {"ctrlTyp": selection}}}).encode(), 1,
        )

    try:
        port = next(entity for entity in added if entity.unique_id == "vivosun_growhub_e25_ctrlTyp")
        await report(40, "desired", 2)
        assert not port.available
        await report(42, "reported", 5)
        assert port.available and port.native_value == "Duct Fan"
        assert coordinator.selected_controls("e25") == {"dFan"}
        await report(41, "reported", 4)
        assert port.native_value == "Duct Fan"
        await report(43, "reported", 11)
        assert port.native_value == "Circulation Fan"
        assert coordinator.selected_controls("e25") == {"cFan"}
        await report(44, "reported", 12)
        assert port.native_value == "Light"
        assert coordinator.selected_controls("e25") == {"light"}
        await report(45, "reported", 13)
        assert port.native_value == "Unknown (13)"
        assert not coordinator.selected_controls("e25")
        await report(46, "reported", -1)
        assert port.available and port.native_value == "Unknown (-1)"
        assert not coordinator.selected_controls("e25")
        await coordinator._disconnect_mqtt_client()
        assert not port.available
    finally:
        await coordinator.async_shutdown()


async def test_s04_future_metadata_does_not_block_fresh_successor(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    device = coordinator._api._parse_device_entry({
        "deviceId": "dev", "name": "E42A+", "clientId": "synthetic-VSCTLE42AP-1",
        "topicPrefix": "synthetic/topic", "scene": {"sceneId": 12}, "deviceGroupId": 16,
    }, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._build_topic_maps()
    mqtt = MagicMock(is_connected=True)
    mqtt.disconnect = AsyncMock()
    coordinator._mqtt_client = mqtt
    now = int(datetime.now(tz=UTC).timestamp())

    async def report(version: int, state: dict[str, int], stamps: dict[str, int]) -> None:
        document = {"version": version, "state": {"reported": state},
                    "metadata": {"reported": {key: {"timestamp": stamp} for key, stamp in stamps.items()}}}
        await coordinator._handle_mqtt_publish(
            "$aws/things/synthetic-VSCTLE42AP-1/shadow/update/accepted", json.dumps(document).encode(), 1,
        )

    with patch("custom_components.vivosun_growhub.coordinator.datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime.fromtimestamp(now, tz=UTC)
        await report(10, {"connected": 1, "pCo2": 867, "pLgt": 3072},
                     {"pCo2": now - 10, "pLgt": now - 10})
        assert shadow_slice(coordinator, device.device_id, "e42ap_reported")["pCo2"] == 867

        await report(11, {"pCo2": 1310, "pLgt": 2000},
                     {"pCo2": now + 3600, "pLgt": now - 5})
        readings = shadow_slice(coordinator, device.device_id, "e42ap_reported")
        assert readings["pCo2"] is None
        assert readings["pLgt"] == 2000

        await report(12, {"pCo2": 930, "pLgt": 100}, {"pCo2": now, "pLgt": now - 20})
        readings = shadow_slice(coordinator, device.device_id, "e42ap_reported")
        assert readings["pCo2"] == 930
        assert readings["pLgt"] == 2000

        await report(13, {"pLgt": 1500}, {"pLgt": now + 3600})
        assert shadow_slice(coordinator, device.device_id, "e42ap_reported")["pLgt"] is None
        clock.now.return_value = datetime.fromtimestamp(now + 3600, tz=UTC)
        coordinator.data = coordinator._build_state_snapshot()
        assert shadow_slice(coordinator, device.device_id, "e42ap_reported")["pLgt"] is None
    await coordinator.async_shutdown()


@pytest.mark.parametrize(("model", "expected"), [
    ("VSPLUGA22", {"pTemp": ("Probe Temperature", 23.45, "°C"),
                   "pHumi": ("Probe Humidity", 60.12, "%"), "pVpd": ("Probe VPD", 1.45, "kPa")}),
    ("VSCTLE42A", {"inTemp": ("Probe Temperature", 23.45, "°C"),
                   "inHumi": ("Probe Humidity", 60.12, "%"), "inVpd": ("Probe VPD", 1.45, "kPa"),
                   "outTemp": ("Built-in Temperature", 18.76, "°C"),
                   "outHumi": ("Built-in Humidity", 52.34, "%"), "outVpd": ("Built-in VPD", 0.98, "kPa"),
                   "coreTemp": ("Core Temperature", 38.39, "°C"), "rssi": ("WiFi Signal", -35, "dBm")}),
    ("VSCTLE42AP", {"inTemp": ("Probe Temperature", 23.45, "°C"),
                    "inHumi": ("Probe Humidity", 60.12, "%"), "inVpd": ("Probe VPD", 1.45, "kPa"),
                    "outTemp": ("Built-in Temperature", 18.76, "°C"),
                    "outHumi": ("Built-in Humidity", 52.34, "%"), "outVpd": ("Built-in VPD", 0.98, "kPa"),
                    "coreTemp": ("Core Temperature", 38.39, "°C"), "rssi": ("WiFi Signal", -35, "dBm")}),
    ("VSSBS40", {"rTemp": ("Root Temperature", 25.5, "°C"), "hTemp": ("Heater Temperature", 41.62, "°C"),
                 "pTemp": ("Dome Temperature", 23.45, "°C"), "pHumi": ("Dome Humidity", 60.12, "%"),
                 "pVpd": ("VPD", 1.45, "kPa")}),
])
async def test_rest_and_mqtt_readings_keep_names_values_and_units(
    hass: HomeAssistant, model: str, expected: dict[str, tuple[str, float, str]],
) -> None:
    coordinator = VivosunCoordinator(hass, cast("object", None), email="test", password="test")
    raw = {"deviceId": "dev", "name": "Device", "clientId": f"synthetic-{model}-1",
           "topicPrefix": "synthetic/topic", "onlineStatus": 1, "scene": {"sceneId": 12}}
    device = coordinator._api._parse_device_entry(raw, category_key="GROW", index=0)
    assert device is not None
    coordinator._all_devices = coordinator._devices = [device]
    coordinator._build_topic_maps()
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    sample = {"pTemp": 2345, "pHumi": 6012, "pVpd": 145, "bTemp": 1876, "bHumi": 5234, "bVpd": 98,
              "coreTemp": 3839, "rssi": -35, "rTemp": 2550, "hTemp": 4162, "waterLv": 7500, "waterT": 2226}
    if model == "VSCTLE42A":
        sample = {"inTemp": 2345, "inHumi": 6012, "inVpd": 145,
                  "outTemp": 1876, "outHumi": 5234, "outVpd": 98,
                  "coreTemp": 3839, "rssi": -35, "waterLv": 7500, "waterT": 2226}
    coordinator._api._request_json = AsyncMock(return_value={
        "iotDataLogList": [{"time": int(datetime.now(tz=UTC).timestamp()), **sample}],
    })
    entry = MockConfigEntry(domain=DOMAIN, title="test", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[SensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    entities = {entity.unique_id.removeprefix("vivosun_growhub_dev_"): entity for entity in added}
    await coordinator._refresh_point_log()
    coordinator.data = coordinator._build_state_snapshot()
    assert coordinator._sensor_states["dev"]["rssi"] == -35
    if model != "VSSBS40":
        assert coordinator._sensor_states["dev"]["waterT"] == 2226
    for key, reading in expected.items():
        entity = entities[key]
        assert (entity.name, entity.native_value, entity.native_unit_of_measurement) == reading
    coordinator._sensor_states.clear()
    coordinator._sample_times.clear()
    await coordinator._handle_mqtt_publish("synthetic/topic/channel/app", json.dumps(sample).encode(), 1)
    for key, reading in expected.items():
        entity = entities[key]
        mqtt_reading = (reading[0], None, reading[2]) if key in ("rTemp", "hTemp") else reading
        assert (entity.name, entity.native_value, entity.native_unit_of_measurement) == mqtt_reading
    await coordinator.async_shutdown()
