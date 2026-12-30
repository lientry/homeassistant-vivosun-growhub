from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.vivosun_growhub.entity_helpers import is_entity_available
from custom_components.vivosun_growhub.gardens import Garden, GardenInventory, GardenMember
from custom_components.vivosun_growhub.models import MqttRoute
from custom_components.vivosun_growhub.mqtt_client import MQTTConnectionError
from custom_components.vivosun_growhub.sensor import _ALL_SENSOR_DESCRIPTIONS, VivosunChannelSensorEntity
from tests.test_coordinator import _garden_coordinator, _GardenApiStub, _MqttStub, _start_gardens

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest import MonkeyPatch

    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
    from custom_components.vivosun_growhub.models import AuthTokens, DeviceInfo

_VALUES = {"inTemp": 1961, "inHumi": 6004, "inVpd": 91, "outTemp": 1816, "outHumi": 6334,
           "outVpd": 76, "coreTemp": 6295, "rssi": -42, "light": {"lv": 10}}


def _frame(stamp: int, values: object, device: str = "device-1") -> bytes:
    return json.dumps({"timestamp": stamp, "deviceId": device, "reportType": 0, "param": values}).encode()


async def test_ten_fallback_devices_share_one_budget(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    api.devices = [
        replace(api.devices[1], device_id=f"d{i}", mqtt_route=MqttRoute(f"t{i}", f"p{i}"), scene_id=100 + i % 6)
        for i in range(10)
    ]
    api.gardens = GardenInventory(tuple(
        Garden(100 + i, 600, "Test", "UTC", tuple(GardenMember(f"d{n}", f"t{n}") for n in range(i, 10, 6)))
        for i in range(6)
    ))
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    polled: list[str] = []
    now = 0.0
    monkeypatch.setattr("custom_components.vivosun_growhub.budget.monotonic", lambda: now)
    original = api.get_point_log

    async def read(tokens: AuthTokens, device: DeviceInfo, **kwargs: int) -> dict[str, int | None]:
        with coordinator._budget.request(login=False):
            polled.append(device.device_id)
            return await original(tokens, device, **kwargs)

    monkeypatch.setattr(api, "get_point_log", read)
    await _start_gardens(coordinator)
    try:
        assert len(polled) == 2
        assert sum(call.startswith("get_garden_plans") for call in api.calls) == 3
        await coordinator._async_update_data()
        assert len(polled) == 2
        for _ in range(8):
            now += 240
            with patch.object(hass.loop, "time", return_value=coordinator._next_point_poll + 1):
                await coordinator._async_update_data()
        assert sorted(polled) == [f"d{i}" for i in range(10)]
        for _ in range(3):
            coordinator._next_plan_poll = 0
            await coordinator._async_garden_tick(datetime.now(UTC))
            await asyncio.gather(*coordinator._garden_read_tasks.values())
        assert all(api.calls.count(f"get_garden_plans:{100 + i}") == 1 for i in range(6))
        await coordinator.async_refresh_inventory(force=True)
        assert all(api.calls.count(f"get_garden_plans:{100 + i}") == 2 for i in range(6))
        coordinator._budget.configure(15)
        for _ in range(5):
            with coordinator._budget.request(login=False):
                pass
        await coordinator._refresh_point_log()
        assert len(polled) == 10
        assert coordinator.rest_budget["remaining"] == 0
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("size", "strict", "age"), [
    (2, None, 60), (2, None, 120), (2, None, 170), (10, None, 60), (20, None, 60), (10, 30, 60),
])
async def test_rest_rotation_across_hour_boundary(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, size: int, strict: int | None, age: int,
) -> None:
    api = _GardenApiStub()
    api.devices[0] = replace(api.devices[0], model="VSSBS40", device_type="vseed")
    api.devices[1] = replace(api.devices[1], model="VSHTW72", device_type="heater")
    api.devices.extend(
        replace(api.devices[0], device_id=f"device-{n}", mqtt_route=MqttRoute(f"t{n}", f"p{n}"))
        for n in range(3, size + 1)
    )
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    coordinator._budget.configure(strict)
    visits: dict[str, list[float]] = {device.device_id: [] for device in api.devices}
    elapsed = 0.0
    start = hass.loop.time()
    base = datetime.now(UTC)
    monkeypatch.setattr("custom_components.vivosun_growhub.budget.monotonic", lambda: elapsed)

    async def read(tokens: AuthTokens, device: DeviceInfo, **kwargs: int) -> dict[str, int | None]:
        with coordinator._budget.request(login=False, point_device=device.device_id):
            visits[device.device_id].append(elapsed)
            stamp = kwargs["end_time"] - age
            if device.device_id == "device-1":
                return {"sample_time": stamp, "heat.lv": 75, "output_time": stamp}
            return {"sample_time": kwargs["end_time"] - min(age, 120), "pTemp": 2300}

    monkeypatch.setattr(api, "get_point_log", read)
    await _start_gardens(coordinator)
    try:
        monkeypatch.setattr(coordinator, "async_refresh_inventory", AsyncMock())
        with patch("custom_components.vivosun_growhub.coordinator.datetime", wraps=datetime) as clock:
            while elapsed < 7200:
                assert coordinator.update_interval is not None
                elapsed += coordinator.update_interval.total_seconds() + 0.2
                clock.now.return_value = base + timedelta(seconds=elapsed)
                with patch.object(hass.loop, "time", return_value=start + elapsed):
                    if size <= 10 and strict is None:
                        before = coordinator._build_state_snapshot()["sensors"]
                        if age <= 120:
                            assert before["device-1"]["heat.lv"] == 75
                        for device_id, attempts in visits.items():
                            if attempts and device_id != "device-1":
                                assert before[device_id]["pTemp"] == 2300
                    await coordinator._async_update_data()
                    assert coordinator.rest_budget["used"] <= (strict or 240)
        assert all(any(attempt > 3600 for attempt in attempts) for attempts in visits.values())
        if size == 2 and age == 60:
            assert 45 <= coordinator.rest_budget["used"] <= 60
        if age == 170:
            assert len(visits["device-1"]) <= 181
            assert len(visits["device-2"]) >= 40
    finally:
        await coordinator.async_shutdown()


async def test_full_budget_preserves_garden_until_inventory_due(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        assert coordinator.garden_plan_read(66078).status == "current"
        coordinator._budget.configure(15)
        for _ in range(coordinator._budget.remaining):
            with coordinator._budget.request(login=False):
                pass
        api.calls.clear()
        await coordinator._async_update_data()
        assert coordinator.garden_plan_read(66078).status == "current"
        coordinator._inventory_last_attempt = datetime.now(UTC) - timedelta(minutes=31)
        await coordinator.async_refresh_inventory()
        assert coordinator.garden_plan_read(66078).status == "stale"
        assert not api.calls
    finally:
        await coordinator.async_shutdown()


async def test_plan_clear_and_restore_refresh_only_once_per_change(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        plan = {"stage1": {"startT": 42}}
        now = 0
        monkeypatch.setattr("custom_components.vivosun_growhub.budget.monotonic", lambda: now)
        api.calls.clear()
        for version, value, count in [(1, plan, 1), (2, None, 2), (3, None, 2), (1, plan, 2), (4, plan, 3)]:
            now += 1900
            payload = {"version": version, "state": {"reported": {"plan": value}}}
            await mqtt.emit("$aws/things/thing-1/shadow/update/accepted", json.dumps(payload).encode())
            await asyncio.gather(*coordinator._garden_read_tasks.values())
            assert api.calls == ["get_garden_plans:66078"] * count
    finally:
        await coordinator.async_shutdown()


async def test_noisy_plans_do_not_consume_fallback_capacity(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        api.calls.clear()
        for n in range(5):
            report = {"state": {"reported": {"plan": {"stage1": {"startT": n}}}}}
            await _MqttStub.instances[0].emit(
                "$aws/things/thing-1/shadow/update/accepted", json.dumps(report).encode(),
            )
            await asyncio.gather(*coordinator._garden_read_tasks.values())
        assert api.calls.count("get_garden_plans:66078") == 2
        assert coordinator.garden_plan_read(66078).status == "stale"
        await coordinator._refresh_point_log(limit=1)
        assert api.calls[-1] == "get_point_log"
    finally:
        await coordinator.async_shutdown()


async def test_live_status_and_fallback(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    api.devices[0] = replace(api.devices[0], model="VSCTL002", device_type="controller")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        topic = "topic/1/data-log/status"
        assert (topic, 1) in mqtt.subscribed_topics
        assert ("topic/2/data-log/status", 1) in mqtt.subscribed_topics
        stamp = int(datetime.now(UTC).timestamp()) - 2
        for bad in [_frame(stamp, _VALUES, "device-2"), _frame(stamp - 190, _VALUES),
                    _frame(stamp + 900, _VALUES), _frame(stamp, []), b"bad"]:
            await mqtt.emit(topic, bad)
        assert not coordinator.data["sensors"].get("device-1")
        await mqtt.emit(topic, _frame(stamp, {"outTemp": 1816}))
        api.calls.clear()
        await coordinator._refresh_point_log()
        assert api.calls.count("get_point_log") == 2
        await mqtt.emit(topic, _frame(stamp + 1, _VALUES))
        for older in (stamp, stamp + 1):
            await mqtt.emit(topic, _frame(older, {"outTemp": 9999}))
        values = coordinator.data["sensors"]["device-1"]
        assert values == {"probe_temperature": 1961, "probe_humidity": 6004, "probe_vpd": 91,
                          "built_in_temperature": 1816, "built_in_humidity": 6334, "built_in_vpd": 76,
                          "coreTemp": 6295, "rssi": -42}
        assert "light" not in coordinator.data["shadows"].get("device-1", {})
        api.calls.clear()
        await coordinator._refresh_point_log()
        assert api.calls == ["get_point_log"]
        await mqtt.emit("topic/2/data-log/status", _frame(stamp, {"coreTemp": 8255, "rssi": -55}, "device-2"))
        api.calls.clear()
        await coordinator._refresh_point_log()
        assert not api.calls
        await mqtt.emit(topic, _frame(stamp + 2, {"inTemp": -6666}))
        assert coordinator.data["sensors"]["device-1"]["probe_temperature"] is None
        assert coordinator.data["sensors"]["device-1"]["probe_humidity"] == 6004
        assert not coordinator._live_complete(api.devices[1])
        await coordinator._connect_mqtt()
        mqtt = _MqttStub.instances[-1]
        assert (topic, 1) in mqtt.subscribed_topics
        original = api.devices.pop(1)
        await coordinator.async_refresh_inventory(force=True)
        assert original not in coordinator._all_devices
        api.devices.append(replace(original, mqtt_route=MqttRoute("thing-1", "moved")))
        await coordinator.async_refresh_inventory(force=True)
        assert ("moved/data-log/status", 1) in mqtt.subscribed_topics
        assert coordinator._route_topic_to_device(topic) is None
        assert not coordinator._live_complete(api.devices[1])
        assert "device-1" not in coordinator.data["sensors"]
        await mqtt.emit("moved/data-log/status", _frame(stamp, {"inTemp": 2010}))
        assert coordinator.data["sensors"]["device-1"]["probe_temperature"] == 2010
    finally:
        await coordinator.async_shutdown()


async def test_live_readings_do_not_reauthorize_controls_after_disconnect(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    device = api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        sensors = {
            desc.channel_key: VivosunChannelSensorEntity(coordinator, None, desc, "device-1")
            for desc in _ALL_SENSOR_DESCRIPTIONS
        }
        await mqtt.emit("$aws/things/thing-1/shadow/update/accepted", b'{"state":{"reported":{"connected":0}}}')
        now = int(datetime.now(UTC).timestamp())
        await mqtt.emit("topic/1/data-log/status", _frame(now - 1, {"inTemp": 2500, "inHumi": 6000}))
        assert sensors["inTemp"].available and sensors["inVpd"].available
        assert not sensors["outTemp"].available
        await mqtt.emit("topic/1/data-log/status", _frame(now, _VALUES))
        assert coordinator._live_complete(device)
        assert sensors["outTemp"].available and sensors["rssi"].available
        assert not is_entity_available(coordinator, "device-1")
        with patch("custom_components.vivosun_growhub.coordinator.datetime") as clock:
            clock.now.return_value = datetime.fromtimestamp(now + 181, UTC)
            assert not sensors["inTemp"].available
    finally:
        await coordinator.async_shutdown()


async def test_cached_vpd_does_not_mask_live_computation_after_disconnect(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    now = int(datetime.now(UTC).timestamp())
    api.point_log = {"inVpd": 180, "inHumi": 5500, "sample_time": now - 60}
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        desc = next(d for d in _ALL_SENSOR_DESCRIPTIONS if d.channel_key == "inVpd")
        sensor = VivosunChannelSensorEntity(coordinator, None, desc, "device-1")
        assert sensor.available and sensor.native_value == 1.8
        await mqtt.emit("$aws/things/thing-1/shadow/update/accepted", b'{"state":{"reported":{"connected":0}}}')
        topic = "topic/1/data-log/status"
        await mqtt.emit(topic, _frame(now - 2, {"inTemp": 2500}))
        assert not sensor.available and sensor.native_value is None
        assert sensor.extra_state_attributes == {"quantity": "vpd", "source": "unavailable"}
        await mqtt.emit(topic, _frame(now - 1, {"inHumi": 6000}))
        assert sensor.available and sensor.native_value == 1.27
        assert sensor.extra_state_attributes == {"quantity": "vpd", "source": "computed"}
        await mqtt.emit(topic, _frame(now, {"inVpd": 0}))
        assert sensor.available and sensor.native_value == 0.0
        assert sensor.extra_state_attributes == {"quantity": "vpd", "source": "reported"}
        assert not is_entity_available(coordinator, "device-1")
    finally:
        await coordinator.async_shutdown()


async def test_live_clock_skew_does_not_extend_freshness_or_reverse_order(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    device = api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        topic = "topic/1/data-log/status"
        now = int(datetime.now(UTC).timestamp())
        with patch("custom_components.vivosun_growhub.coordinator.datetime") as clock:
            clock.now.return_value = datetime.fromtimestamp(now, UTC)
            await mqtt.emit(topic, _frame(now + 6, _VALUES))
            assert not coordinator._live_complete(device)
            await mqtt.emit(topic, _frame(now + 5, _VALUES))
            assert coordinator._live_complete(device)
            assert coordinator.data["sensors"]["device-1"]["probe_temperature"] == 1961
            clock.now.return_value = datetime.fromtimestamp(now + 4, UTC)
            await mqtt.emit(topic, _frame(now + 3, {"inTemp": 3200}))
            await mqtt.emit(topic, _frame(now + 5, {"inTemp": 3300}))
            assert coordinator.data["sensors"]["device-1"]["probe_temperature"] == 1961
            clock.now.return_value = datetime.fromtimestamp(now + 181, UTC)
            assert not coordinator._live_complete(device)
            clock.now.return_value = datetime.fromtimestamp(now + 301, UTC)
            assert "probe_temperature" not in coordinator._build_state_snapshot()["sensors"]["device-1"]
    finally:
        await coordinator.async_shutdown()


async def test_channel_receipt_neither_displaces_nor_blocks_timestamped_samples(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        topic = "topic/1/data-log/status"
        channel = "topic/1/channel/app"
        now = int(datetime.now(UTC).timestamp())
        coordinator._set_shadow_connection_state("device-1", False)
        await mqtt.emit(channel, b'{"msgType":1,"data":{}}')
        assert coordinator._shadow_connection_state("device-1") is False
        await mqtt.emit(topic, _frame(now - 90, {"inTemp": 2000}))
        await mqtt.emit(channel, b'{"inTemp":1900,"inHumi":6500}')
        assert coordinator._shadow_connection_state("device-1") is True
        values = coordinator.data["sensors"]["device-1"]
        assert values["probe_temperature"] == 2000
        assert values["probe_humidity"] == 6500
        await mqtt.emit(topic, _frame(now - 30, {"inTemp": 2100, "inHumi": 6600}))
        values = coordinator.data["sensors"]["device-1"]
        assert values["probe_temperature"] == 2100
        assert values["probe_humidity"] == 6600
    finally:
        await coordinator.async_shutdown()


async def test_partial_reports_use_newest_field_even_when_unavailable(
    hass: HomeAssistant, monkeypatch: MonkeyPatch,
) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        topic = "topic/1/data-log/status"
        now = int(datetime.now(UTC).timestamp())
        await mqtt.emit(topic, _frame(now - 90, {"inTemp": 2100, "inHumi": 6000, "outTemp": 1900}))
        api.point_log = {"inTemp": None, "inHumi": 6100, "sample_time": now - 30}
        await coordinator._refresh_point_log()
        for stamp in (now - 60, now - 30):
            await mqtt.emit(topic, _frame(stamp, {"inTemp": 2200, "inHumi": 6200, "rssi": -55}))
            values = coordinator.data["sensors"]["device-1"]
            assert values["probe_temperature"] is None
            assert values["probe_humidity"] == 6100
            assert values["built_in_temperature"] == 1900
            assert values["rssi"] == -55
        await mqtt.emit(topic, _frame(now, {"inTemp": 2300}))
        assert coordinator.data["sensors"]["device-1"]["probe_temperature"] == 2300
    finally:
        await coordinator.async_shutdown()


async def test_independent_expiry_during_rest_outage(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSCTLE42A")
    now = int(datetime.now(UTC).timestamp())
    api.point_log = {"inTemp": 2500, "inHumi": 6000, "sample_time": now - 240}
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        sensors = {
            desc.channel_key: VivosunChannelSensorEntity(coordinator, None, desc, "device-1")
            for desc in _ALL_SENSOR_DESCRIPTIONS
        }
        assert sensors["inVpd"].native_value == 1.27
        mqtt = _MqttStub.instances[0]
        topic = "topic/1/data-log/status"
        await mqtt.emit(topic, _frame(now, {"inTemp": 2600}))
        await coordinator._refresh_point_log()
        api.point_log = {}
        await coordinator._refresh_point_log()
        with patch("custom_components.vivosun_growhub.coordinator.datetime") as clock:
            clock.now.return_value = datetime.fromtimestamp(now + 61, UTC)
            await coordinator._async_garden_tick(clock.now())
            assert sensors["inTemp"].native_value == 26
            assert not sensors["inHumi"].available
            assert not sensors["inVpd"].available
            assert is_entity_available(coordinator, "device-1")
            await mqtt.emit(topic, _frame(now + 61, {"inHumi": 5500}))
            assert sensors["inHumi"].available
            assert sensors["inVpd"].native_value == 1.51
            clock.now.return_value = datetime.fromtimestamp(now + 301, UTC)
            await coordinator._async_garden_tick(clock.now())
            assert not sensors["inTemp"].available
            assert sensors["inHumi"].available
    finally:
        await coordinator.async_shutdown()


async def test_denied_telemetry_does_not_prevent_control(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    subscribe = _MqttStub.subscribe

    async def restrict(self: _MqttStub, topics: list[tuple[str, int]]) -> None:
        if any(topic.endswith("/data-log/status") for topic, _ in topics):
            raise MQTTConnectionError("denied")
        await subscribe(self, topics)

    monkeypatch.setattr(_MqttStub, "subscribe", restrict)
    await _start_gardens(coordinator)
    try:
        assert coordinator.is_mqtt_connected
        assert api.calls.count("get_point_log") == 2
        assert ("$aws/things/thing-1/shadow/update/rejected", 1) in _MqttStub.instances[0].subscribed_topics
    finally:
        await coordinator.async_shutdown()


_ACCESSORIES = [
    ("VSPLUGA22", "outlet", {"plug1": {"mode": 0, "lv": 0}, "coreTemp": 7599, "rssi": -50}, None),
    ("VSHTW70", "heater", {"heat": {"mode": 0, "lv": 40, "state": 1}, "rssi": -62}, "heat.lv"),
    ("VSHTW72", "heater", {"heat": {"mode": 0, "lv": 40, "state": 1}, "rssi": -53}, "heat.lv"),
    ("VSHUMH05", "humidifier", {"hmdf": {"mode": 2, "lv": 40}, "coreTemp": 6632, "waterLv": 20000}, "hmdf.lv"),
]


async def _polled(coordinator: VivosunCoordinator, api: _GardenApiStub, device_id: str) -> bool:
    polled: set[str] = set()
    read = api.get_point_log

    async def record(tokens: object, device: DeviceInfo, **window: int) -> object:
        polled.add(device.device_id)
        return await read(tokens, device, **window)

    with patch.object(api, "get_point_log", record):
        await coordinator._refresh_point_log()
    return device_id in polled


@pytest.mark.parametrize(("model", "kind", "extra", "output"), _ACCESSORIES)
@pytest.mark.parametrize("primary", [True, False])
async def test_accessory_live_readings_replace_polling(
    hass: HomeAssistant, monkeypatch: MonkeyPatch, model: str, kind: str, extra: dict[str, object],
    output: str | None, primary: bool,
) -> None:
    api = _GardenApiStub()
    index, number = (1, 1) if primary else (0, 2)
    api.devices[index] = replace(api.devices[index], model=model, device_type=kind)
    device = api.devices[index]
    device_id, topic = device.device_id, f"topic/{number}/data-log/status"
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        mqtt = _MqttStub.instances[0]
        assert (topic, 1) in mqtt.subscribed_topics
        assert coordinator._route_topic_to_device(topic) == device_id
        stamp = int(datetime.now(UTC).timestamp()) - 10
        frame = {"pTemp": 2091, "pHumi": 5443, "pVpd": 112, **extra}
        assert await _polled(coordinator, api, device_id)
        await mqtt.emit(topic, _frame(stamp, frame, device_id))
        values = coordinator.data["sensors"][device_id]
        assert (values["pTemp"], values["pHumi"], values["pVpd"]) == (2091, 5443, 112)
        assert not await _polled(coordinator, api, device_id)
        if output is not None:
            assert values[output] == 40
            channel = output.split(".")[0]
            await mqtt.emit(topic, _frame(stamp - 1, {channel: {"lv": 90}}, device_id))
            assert coordinator.data["sensors"][device_id][output] == 40
            for offset, level in enumerate((101, True, "5", None), start=1):
                await mqtt.emit(topic, _frame(stamp + offset, {channel: {"lv": level}}, device_id))
                assert coordinator.data["sensors"][device_id][output] is None
            assert await _polled(coordinator, api, device_id)
            await mqtt.emit(topic, _frame(stamp + 5, {channel: {"lv": 0}}, device_id))
            assert coordinator.data["sensors"][device_id][output] == 0
        with patch("custom_components.vivosun_growhub.coordinator.datetime") as clock:
            clock.now.return_value = datetime.fromtimestamp(stamp + 186, UTC)
            if output is not None:
                assert output not in coordinator._build_state_snapshot()["sensors"][device_id]
            assert await _polled(coordinator, api, device_id)
    finally:
        await coordinator.async_shutdown()


async def test_accessory_without_a_probe_keeps_polling(hass: HomeAssistant, monkeypatch: MonkeyPatch) -> None:
    api = _GardenApiStub()
    api.devices[1] = replace(api.devices[1], model="VSPLUGA22", device_type="outlet")
    coordinator, _ = _garden_coordinator(hass, monkeypatch, api)
    await _start_gardens(coordinator)
    try:
        stamp = int(datetime.now(UTC).timestamp())
        unplugged = {"pTemp": -6666, "pHumi": -6666, "pVpd": -6666}
        await _MqttStub.instances[0].emit("topic/1/data-log/status", _frame(stamp, unplugged))
        assert coordinator.data["sensors"]["device-1"]["pTemp"] is None
        assert await _polled(coordinator, api, "device-1")
    finally:
        await coordinator.async_shutdown()
