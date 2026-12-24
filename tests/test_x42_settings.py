from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import time, timedelta
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest
from homeassistant.components.climate.const import HVACMode
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.binary_sensor import VivosunLowWaterBinarySensorEntity
from custom_components.vivosun_growhub.binary_sensor import async_setup_entry as setup_binary
from custom_components.vivosun_growhub.climate import VivosunHeaterClimateEntity
from custom_components.vivosun_growhub.climate import async_setup_entry as setup_climate
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.models import MqttRoute, RuntimeData
from custom_components.vivosun_growhub.number import VivosunX42Number
from custom_components.vivosun_growhub.number import async_setup_entry as setup_number
from custom_components.vivosun_growhub.select import VivosunX42AILevel
from custom_components.vivosun_growhub.select import async_setup_entry as setup_select
from custom_components.vivosun_growhub.sensor import (
    VivosunChannelSensorEntity,
    VivosunX42AccessoryLevel,
    VivosunX42VPDTarget,
)
from custom_components.vivosun_growhub.sensor import async_setup_entry as setup_sensor
from custom_components.vivosun_growhub.switch import VivosunX42AISwitch
from custom_components.vivosun_growhub.switch import async_setup_entry as setup_switch
from custom_components.vivosun_growhub.time import VivosunX42LightStart
from custom_components.vivosun_growhub.time import async_setup_entry as setup_time
from custom_components.vivosun_growhub.x42 import AI_SETTINGS
from tests.test_light_pending import _LocalMqtt, _receive, _setup

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from homeassistant.core import HomeAssistant
    from homeassistant.util.unit_system import UnitSystem

    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator


class _Mqtt(_LocalMqtt):
    def __init__(self) -> None:
        super().__init__()
        self.qos: list[int] = []

    async def publish(self, topic: str, payload: bytes, qos: int = 0) -> None:
        self.qos.append(qos)
        self.published.append((topic, json.loads(payload)))


def _x42(hass: HomeAssistant, count: int = 1) -> tuple[VivosunCoordinator, _Mqtt]:
    coordinator, _, _ = _setup(hass, count=count, model="VSCTLX42")
    mqtt = _Mqtt()
    coordinator._mqtt_client = cast("object", mqtt)
    coordinator._subscribed_routes.update(route for _, route in coordinator._routed_devices(coordinator._devices))
    return coordinator, mqtt


@pytest.fixture
async def x42(hass: HomeAssistant) -> AsyncIterator[tuple[VivosunCoordinator, _Mqtt]]:
    coordinator, mqtt = _x42(hass)
    try:
        yield coordinator, mqtt
    finally:
        await coordinator.async_shutdown()


@pytest.fixture
async def x42_pair(hass: HomeAssistant) -> AsyncIterator[tuple[VivosunCoordinator, _Mqtt]]:
    coordinator, mqtt = _x42(hass, count=2)
    try:
        yield coordinator, mqtt
    finally:
        await coordinator.async_shutdown()


def _report() -> dict[str, object]:
    return {
        "aiMode": 1, "tUnit": 0, "connected": 1,
        "algo": {"target": {
            "policy": 0, "stage": 1, "tarTD": 2500, "tarTN": 2200,
            "tarHD": 6000, "tarHN": 6000, "tarVD": 80, "tarVN": 50,
            "lgtTim": 10800, "lgtDur": 64800, "lgtSun": 600, "lgtLv": 55,
        }},
        "ble": {"p0": {"stat": 1, "prod": 18}, "p1": {"stat": 1, "prod": 23}},
        "heat": {
            "state": 1, "mode": 0, "lv": 0, "tTemp": 2500, "lvMax": 100,
            "minTemp": 1600, "maxTemp": 2800, "tStep": 30, "tVpd": 100,
        },
        "hmdf": {
            "mode": 0, "lv": 0, "waterWarn": 0, "manu": {"lv": 0},
            "auto": {"tHumi": 2000, "tVpd": 100, "lvOn": 35, "maxHumi": 10000},
            "cycle": {"lvOn": 35, "lvOff": 0, "tOffset": 0, "onDur": 3600, "offDur": 3600},
            "timer": {"setTime": 3600, "lvOn": 35, "startTime": 0},
        },
    }


async def test_x42_ai_entities_and_exact_writes(
    hass: HomeAssistant, x42: tuple[VivosunCoordinator, _Mqtt], monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator, mqtt = x42
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    monkeypatch.setattr("custom_components.vivosun_growhub.select.async_get_current_platform", MagicMock)
    added: list[object] = []
    for setup in (setup_select, setup_number, setup_time, setup_switch, setup_sensor):
        await setup(hass, entry, added.extend)
    policy, = [e for e in added if isinstance(e, VivosunX42AILevel)]
    switch, = [e for e in added if isinstance(e, VivosunX42AISwitch)]
    start, = [e for e in added if isinstance(e, VivosunX42LightStart)]
    numbers = {e.unique_id: e for e in added if isinstance(e, VivosunX42Number)}
    targets = {e.unique_id: e for e in added if isinstance(e, VivosunX42VPDTarget)}
    assert len(numbers) == 7 and len(targets) == 2
    assert not policy.available and not start.available and not switch.available
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert policy.current_option == "Standard"
    assert switch.is_on is True and start.native_value == time(3)
    prefix = "vivosun_growhub_light-0_"
    expectations = {
        "ai_target_temperature_day": 25, "ai_target_temperature_night": 22,
        "ai_target_humidity_day": 60, "ai_target_humidity_night": 60,
        "ai_light_brightness": 55, "ai_light_duration": 64800, "ai_light_ramp": 600,
    }
    assert {k: numbers[prefix + k].native_value for k in expectations} == expectations
    assert targets[prefix + "ai_target_vpd_day"].native_value == 0.8
    assert targets[prefix + "ai_target_vpd_night"].native_value == 0.5
    await policy.async_select_option("Eco")
    await numbers[prefix + "ai_target_temperature_day"].async_set_native_value(26.5)
    await numbers[prefix + "ai_target_temperature_night"].async_set_native_value(22.5)
    await numbers[prefix + "ai_target_humidity_day"].async_set_native_value(61)
    await numbers[prefix + "ai_target_humidity_night"].async_set_native_value(58)
    await numbers[prefix + "ai_light_brightness"].async_set_native_value(60)
    await numbers[prefix + "ai_light_duration"].async_set_native_value(57600)
    await numbers[prefix + "ai_light_ramp"].async_set_native_value(300)
    await start.async_set_value(time(4, 30))
    await switch.async_turn_off()
    assert [p["state"] for _, p in mqtt.published] == [
        {"desired": {"algo": {"target": {"policy": 1}}}},
        {"desired": {"algo": {"target": {"tarTD": 2650}}}},
        {"desired": {"algo": {"target": {"tarTN": 2250}}}},
        {"desired": {"algo": {"target": {"tarHD": 6100}}}},
        {"desired": {"algo": {"target": {"tarHN": 5800}}}},
        {"desired": {"algo": {"target": {"lgtLv": 60}}}},
        {"desired": {"algo": {"target": {"lgtDur": 57600}}}},
        {"desired": {"algo": {"target": {"lgtSun": 300}}}},
        {"desired": {"algo": {"target": {"lgtTim": 16200}}}},
        {"desired": {"aiMode": 0}},
    ]
    assert mqtt.qos == [1] * 10
    assert {topic for topic, _ in mqtt.published} == {"$aws/things/thing-0/shadow/update"}
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"desired": {"aiMode": 0, "algo": {"target": {"policy": 1, "tarTD": 2650}}}},
    })
    assert policy.current_option == "Standard" and switch.is_on is True
    assert numbers[prefix + "ai_target_temperature_day"].native_value == 25
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"aiMode": 0, "algo": {"target": {"policy": 1, "tarTD": 2650}}}},
    })
    assert policy.current_option == "Eco" and switch.is_on is False
    assert numbers[prefix + "ai_target_temperature_day"].native_value == 26.5
    assert numbers[prefix + "ai_target_temperature_night"].native_value == 22
    await switch.async_turn_on()
    assert mqtt.published[-1][1]["state"] == {"desired": {"aiMode": 1}}


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), 1e308, 9, 36, 22.25])
async def test_x42_rejects_bad_temperature(x42: tuple[VivosunCoordinator, _Mqtt], value: float) -> None:
    coordinator, mqtt = x42
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    number = VivosunX42Number(coordinator, "light-0", ("algo", "target", "tarTD"), AI_SETTINGS["tarTD"])
    with pytest.raises(ServiceValidationError):
        await number.async_set_native_value(value)
    assert not mqtt.published


@pytest.mark.parametrize(("domain", "units", "value", "expected"), [
    ("number", METRIC_SYSTEM, 25.5, 2550),
    ("number", US_CUSTOMARY_SYSTEM, 77.5, 2550),
    ("climate", METRIC_SYSTEM, 26, 2600),
    ("climate", US_CUSTOMARY_SYSTEM, 78, 2600),
])
async def test_x42_temperature_service_conversion(
    hass: HomeAssistant, x42: tuple[VivosunCoordinator, _Mqtt],
    domain: str, units: UnitSystem, value: float, expected: int,
) -> None:
    coordinator, mqtt = x42
    hass.config.units = units
    assert await async_setup_component(hass, domain, {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain=domain,
        platform_name="vivosun_growhub", platform=None,
        scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    if domain == "number":
        entity = VivosunX42Number(coordinator, "light-0", ("algo", "target", "tarTD"), AI_SETTINGS["tarTD"])
        service, argument = "set_value", "value"
        desired = {"algo": {"target": {"tarTD": expected}}}
    else:
        entity = VivosunHeaterClimateEntity(coordinator, MockConfigEntry(domain=DOMAIN), "light-0", paired=True)
        service, argument = "set_temperature", "temperature"
        desired = {"heat": {"tTemp": expected}}
    try:
        await platform.async_add_entities([entity])
        await hass.async_block_till_done()
        await hass.services.async_call(domain, service, {
            "entity_id": entity.entity_id, argument: value,
        }, blocking=True)
        assert [message["state"] for _, message in mqtt.published] == [{"desired": desired}]
    finally:
        await platform.async_reset()


async def test_x42_cloud_rejection_is_correlated(
    x42_pair: tuple[VivosunCoordinator, _Mqtt], caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator, mqtt = x42_pair
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    path = ("algo", "target", "policy")
    await coordinator.async_set_x42("light-0", path, 1)
    token = mqtt.published[-1][1]["clientToken"]
    rejection = {"clientToken": token, "code": 400}
    await _receive(coordinator, "thing-1", "update/rejected", rejection)
    assert "Cloud rejected" not in caplog.text
    await _receive(coordinator, "thing-0", "update/rejected", rejection)
    assert "Cloud rejected algo.target.policy command (code=400)" in caplog.text
    assert coordinator.x42_value("light-0", path) == 0
    caplog.clear()
    await _receive(coordinator, "thing-0", "update/rejected", rejection)
    assert "Cloud rejected" not in caplog.text


async def test_x42_accessory_remap_requests_recovery_with_ai_active(
    x42: tuple[VivosunCoordinator, _Mqtt],
) -> None:
    coordinator, mqtt = x42
    original = {"connected": 1, "aiMode": 1, "ble": {"p1": {"prod": 23, "stat": 1}}, "heat": {"state": 1}}
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": original},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1000}}}},
    })
    remapped = {**original, "ble": {"p2": {"prod": 23, "stat": 1}}}
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 100, "state": {"reported": original}},
        "current": {"version": 101, "state": {"reported": remapped},
                    "metadata": {"reported": {"ble": {"p2": {"stat": {"timestamp": 1010}}}}}},
    })
    assert coordinator.x42_ai_active("light-0") is True
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    await coordinator._async_refresh_stale_shadow_states()
    topic, request = mqtt.published[-1]
    assert topic == "$aws/things/thing-0/shadow/get"
    await coordinator._async_refresh_stale_shadow_states()
    assert len(mqtt.published) == 1
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"aiMode": 0}},
    })
    assert coordinator.x42_ai_active("light-0") is False
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"aiMode": 1}},
    })
    assert coordinator.x42_ai_active("light-0") is True
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 104, "clientToken": request["clientToken"], "state": {"reported": remapped},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1000}}}},
    })
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    coordinator._last_shadow_refresh_request_at.clear()
    await coordinator._async_refresh_stale_shadow_states()
    assert len(mqtt.published) == 2
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 105, "clientToken": mqtt.published[-1][1]["clientToken"], "state": {"reported": remapped},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1011}}}},
    })
    assert coordinator.x42_value("light-0", ("heat", "state")) == 1
    coordinator._last_shadow_refresh_request_at.clear()
    await coordinator._async_refresh_stale_shadow_states()
    assert len(mqtt.published) == 2


@pytest.mark.parametrize("malformed", [None, "invalid", [], 1])
async def test_x42_malformed_association_parent_revokes_write_authority(
    x42: tuple[VivosunCoordinator, _Mqtt], malformed: object,
) -> None:
    coordinator, mqtt = x42
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert coordinator.x42_paired("light-0", "heat")
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"ble": malformed}},
    })
    assert not coordinator.x42_paired("light-0", "heat")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert not mqtt.published


async def test_x42_settings_require_genuine_current_reports(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    temperature = VivosunX42Number(coordinator, "light-0", ("algo", "target", "tarTD"), AI_SETTINGS["tarTD"])
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"desired": _report()},
    })
    assert not policy.available and not temperature.available
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Eco")
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": _report()},
        "metadata": {"reported": {"algo": {"target": {"policy": {"timestamp": 1100}}}}},
    })
    assert policy.current_option == "Standard" and temperature.native_value == 25
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 102, "state": {"reported": {"algo": {"target": {"policy": 2}}, "tUnit": 1}},
        "metadata": {"reported": {"algo": {"target": {"policy": {"timestamp": 1000}}}}},
    })
    assert policy.current_option == "Standard" and not temperature.available
    with pytest.raises(ServiceValidationError):
        await temperature.async_set_native_value(25)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"algo": {"target": {"policy": None, "tarTD": -6666}}, "tUnit": 0}},
    })
    assert not policy.available and not temperature.available and temperature.native_value is None
    with pytest.raises(ServiceValidationError):
        await temperature.async_set_native_value(25)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"algo": {"target": {"policy": 0}}}},
    })
    assert not policy.available
    await coordinator._disconnect_mqtt_client()
    assert not temperature.available
    coordinator._mqtt_client = cast("object", mqtt := _Mqtt())
    await coordinator._async_request_shadow_refresh("light-0")
    token = mqtt.published[-1][1]["clientToken"]
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 103, "state": {"reported": _report()},
    })
    assert not temperature.available
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 104, "clientToken": token, "state": {"reported": _report()},
    })
    assert policy.current_option == "Standard" and temperature.native_value == 25
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 105, "state": {"reported": {"connected": 0}},
    })
    assert not policy.available and not temperature.available
    assert len(mqtt.published) == 1


async def test_x42_paired_accessories_follow_live_association(
    hass: HomeAssistant, x42_pair: tuple[VivosunCoordinator, _Mqtt],
) -> None:
    coordinator, mqtt = x42_pair
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    added: list[object] = []
    for setup in (setup_binary, setup_climate, setup_number, setup_sensor):
        await setup(hass, entry, added.extend)
    assert not any(
        isinstance(e, (VivosunHeaterClimateEntity, VivosunLowWaterBinarySensorEntity, VivosunX42AccessoryLevel))
        for e in added
    )
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    heater, = [e for e in added if isinstance(e, VivosunHeaterClimateEntity)]
    warning, = [e for e in added if isinstance(e, VivosunLowWaterBinarySensorEntity)]
    levels = {e.unique_id: e for e in added if isinstance(e, VivosunX42AccessoryLevel)}
    numbers = {e.unique_id: e for e in added if isinstance(e, VivosunX42Number)}
    humidifier = levels["vivosun_growhub_light-0_humidifier_reported_level"]
    mist = numbers["vivosun_growhub_light-0_humidifier_mist_level"]
    target = numbers["vivosun_growhub_light-0_humidifier_target_humidity"]
    assert heater.hvac_mode == HVACMode.HEAT and heater.hvac_action is None
    assert heater.native_target_temperature == 25
    assert heater.device_info.identifiers == {(DOMAIN, "light-0")}
    await coordinator._handle_mqtt_publish("topic/0/channel/app", b'{"bTemp": 2400, "pTemp": 2100}', 1)
    assert heater.native_current_temperature == 21
    sensors = {e.unique_id: e for e in added if isinstance(e, VivosunChannelSensorEntity)}
    assert sensors["vivosun_growhub_light-0_inTemp"].native_value == 21
    assert sensors["vivosun_growhub_light-0_outTemp"].native_value == 24
    assert humidifier.native_value == 0 and warning.is_on is False
    assert mist.native_value == 0 and target.native_value == 20
    assert humidifier.extra_state_attributes["maximum_humidity"] == 100
    assert humidifier.extra_state_attributes["cycle_on_seconds"] == 3600
    assert humidifier.extra_state_attributes["timer_level"] == 35
    heater_level = levels["vivosun_growhub_light-0_heater_reported_level"]
    assert heater_level.extra_state_attributes["minimum_temperature"] == 16
    assert heater_level.extra_state_attributes["temperature_step"] == 0.3
    await heater.async_set_hvac_mode(HVACMode.OFF)
    await heater.async_set_temperature(temperature=26)
    await target.async_set_native_value(62)
    await mist.async_set_native_value(60)
    assert [p["state"] for _, p in mqtt.published] == [
        {"desired": {"heat": {"state": 0}}},
        {"desired": {"heat": {"tTemp": 2600}}},
        {"desired": {"hmdf": {"auto": {"tHumi": 6200}}}},
        {"desired": {"hmdf": {"manu": {"lv": 60}}}},
    ]
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"hmdf": {"lv": 85, "waterWarn": 32, "paStat": 2}}},
    })
    assert warning.is_on is True and humidifier.native_value == 85
    assert humidifier.extra_state_attributes["ai_mode_active"] is True
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"hmdf": {"manu": {"lv": 60}}}},
    })
    assert mist.native_value == 60 and humidifier.native_value == 85
    before = len(added)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"ble": {"p0": {"stat": 0}}}},
    })
    assert not warning.available and not mist.available and not humidifier.available
    with pytest.raises(ServiceValidationError):
        await mist.async_set_native_value(50)
    assert heater.available
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 104, "state": {"reported": {"ble": {"p2": {"prod": 18, "stat": 1}}}},
    })
    assert warning.available and warning.is_on is None and not mist.available
    assert len(added) == before
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 105, "state": {"reported": {"hmdf": {"lv": 0, "waterWarn": 0, "manu": {"lv": 35}}}},
    })
    assert warning.is_on is False and mist.native_value == 35
    await _receive(coordinator, "thing-1", "update/accepted", {
        "version": 100, "state": {"reported": {"heat": {"state": 1}, "hmdf": {"lv": 35}}},
    })
    assert len(added) == before
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 106, "state": {"reported": {"ble": {"p3": {"prod": 18, "stat": 1}}}},
    })
    assert not warning.available and not mist.available


async def test_x42_route_retirement_and_other_models_reject_accessory_writes(
    x42_pair: tuple[VivosunCoordinator, _Mqtt],
) -> None:
    coordinator, mqtt = x42_pair
    coordinator._devices[1] = replace(coordinator.devices[1], model="VSCTLE42AP")
    await _receive(coordinator, "thing-1", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert not coordinator.x42_paired("light-1", "heat")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-1", ("heat", "state"), 0)
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert coordinator.x42_paired("light-0", "heat")
    coordinator._reset_shadow_route("light-0", "thing-0")
    coordinator._devices[0] = replace(coordinator.devices[0], mqtt_route=MqttRoute("thing-new", "new/topic"))
    coordinator._build_topic_maps()
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": _report()},
    })
    assert not coordinator.x42_paired("light-0", "heat")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert not mqtt.published
    await _receive(coordinator, "thing-new", "get/accepted", {
        "version": 1, "state": {"reported": _report()},
    })
    assert coordinator.x42_paired("light-0", "heat")
    await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    topic, message = mqtt.published[-1]
    assert topic == "$aws/things/thing-new/shadow/update"
    assert message["state"] == {"desired": {"heat": {"state": 0}}}


async def test_x42_documents_remove_deleted_settings_and_associations(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    before = _report()
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": before},
    })
    assert policy.current_option == "Standard"
    assert coordinator.x42_paired("light-0", "heat")
    after = {**before, "algo": {"target": {}}, "ble": {}}
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 100, "state": {"reported": before}},
        "current": {"version": 101, "state": {"reported": after}},
    })
    assert not policy.available
    assert not coordinator.x42_paired("light-0", "heat")
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Eco")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert not mqtt.published


async def test_x42_full_desired_only_snapshot_revokes_reported_authority(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    switch = VivosunX42AISwitch(coordinator, "light-0")
    before = _report()
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": before},
    })
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 100, "state": {"reported": before}},
        "current": {"version": 101, "state": {"desired": before}},
    })
    assert not policy.available and not switch.available
    assert not coordinator.x42_paired("light-0", "heat")
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Eco")
    assert not mqtt.published


async def test_x42_unit_changes_require_new_temperature_reports(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    temperature = VivosunX42Number(coordinator, "light-0", ("algo", "target", "tarTD"), AI_SETTINGS["tarTD"])
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert temperature.native_value == 25
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"tUnit": 1, "algo": {"target": {"tarTD": 3200}}}},
    })
    assert not temperature.available
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"tUnit": 0}},
    })
    assert not temperature.available
    assert coordinator.x42_value("light-0", ("heat", "tTemp")) is None
    with pytest.raises(ServiceValidationError):
        await temperature.async_set_native_value(26)
    assert not mqtt.published
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"algo": {"target": {"tarTD": 2600}}}},
    })
    assert temperature.native_value == 26


@pytest.mark.parametrize("reconnect", [False, True])
@pytest.mark.parametrize("cached_stamp", [None, 1015])
async def test_x42_celsius_requires_reports_from_current_unit(
    x42: tuple[VivosunCoordinator, _Mqtt], reconnect: bool, cached_stamp: int | None,
) -> None:
    coordinator, mqtt = x42
    temperature = ("algo", "target", "tarTD")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
        "metadata": {"reported": {
            "tUnit": {"timestamp": 1000}, "algo": {"target": {"tarTD": {"timestamp": 1000}}},
        }},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"tUnit": 1, "algo": {"target": {"tarTD": 3200}}}},
        "metadata": {"reported": {
            "tUnit": {"timestamp": 1010}, "algo": {"target": {"tarTD": {"timestamp": 1010}}},
        }},
    })
    if reconnect:
        await coordinator._disconnect_mqtt_client()
        mqtt = _Mqtt()
        coordinator._mqtt_client = cast("object", mqtt)
        await coordinator._async_request_shadow_refresh("light-0")
        token = mqtt.published[-1][1]["clientToken"]
    else:
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 102, "state": {"reported": {"tUnit": 0}},
            "metadata": {"reported": {"tUnit": {"timestamp": 1020}}},
        })
        token = None
    read = {
        "version": 103, "state": {"reported": {
            **_report(), "algo": {"target": {"tarTD": 3200}},
        }},
        "metadata": {"reported": {
            "tUnit": {"timestamp": 1020},
            "algo": {"target": {"tarTD": {"timestamp": cached_stamp}}},
        }},
    }
    if token is not None:
        read["clientToken"] = token
    await _receive(coordinator, "thing-0", "get/accepted", read)
    assert coordinator.x42_value("light-0", temperature) is None
    before = len(mqtt.published)
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", temperature, 26)
    assert len(mqtt.published) == before
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 104, "state": {"reported": {"algo": {"target": {"tarTD": 2600}}}},
        "metadata": {"reported": {"algo": {"target": {"tarTD": {"timestamp": 1021}}}}},
    })
    assert coordinator.x42_value("light-0", temperature) == 2600


async def test_x42_invalid_reported_values_are_not_write_authority(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    heater = VivosunHeaterClimateEntity(coordinator, MockConfigEntry(domain=DOMAIN), "light-0", paired=True)
    warning = VivosunLowWaterBinarySensorEntity(coordinator, "light-0", paired=True)
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {
            "algo": {"target": {"policy": 99}}, "heat": {"state": 2}, "hmdf": {"waterWarn": 1},
        }},
    })
    assert not policy.available and policy.current_option is None
    assert heater.hvac_mode is None
    assert warning.is_on is None
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Eco")
    with pytest.raises(ServiceValidationError):
        await heater.async_set_hvac_mode(HVACMode.OFF)
    assert not mqtt.published


async def test_x42_disconnect_does_not_restore_ai_from_unchanged_documents(
    x42: tuple[VivosunCoordinator, _Mqtt],
) -> None:
    coordinator, mqtt = x42
    switch = VivosunX42AISwitch(coordinator, "light-0")
    before = _report()
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": before},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"connected": 0}},
    })
    assert not switch.available
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 101, "state": {"reported": {**before, "connected": 0}}},
        "current": {"version": 102, "state": {"reported": before}},
    })
    assert not switch.available
    assert not coordinator.x42_paired("light-0", "heat")
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_off()
    assert not mqtt.published
    await coordinator._async_request_shadow_refresh("light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 103, "clientToken": mqtt.published[-1][1]["clientToken"],
        "state": {"reported": before},
    })
    assert switch.is_on is True
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) == 1


async def test_x42_stale_and_desired_connection_cannot_change_report_authority(
    x42: tuple[VivosunCoordinator, _Mqtt],
) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 99, "state": {"reported": {"connected": 0}},
    })
    assert policy.current_option == "Standard"
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"desired": {"connected": 0}},
    })
    assert policy.current_option == "Standard"
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"connected": 0}},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"algo": {"target": {"policy": 1}}}},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 104, "state": {"desired": {"connected": 1}},
    })
    assert not policy.available
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Standard")
    assert not mqtt.published


async def test_x42_partial_reconnect_requests_full_report(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    switch = VivosunX42AISwitch(coordinator, "light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"connected": 0}},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"connected": 1, "aiMode": 1}},
    })
    assert switch.is_on is True and not policy.available
    await coordinator._async_refresh_stale_shadow_states()
    topic, request = mqtt.published[-1]
    assert topic == "$aws/things/thing-0/shadow/get"
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 103, "state": {"reported": _report()},
    })
    assert not policy.available
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 103, "clientToken": request["clientToken"], "state": {"reported": _report()},
    })
    assert policy.current_option == "Standard"
    assert coordinator.x42_paired("light-0", "heat")


async def test_x42_documents_reconcile_known_reported_fields(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, _ = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    current = {"algo": {"target": {"policy": 2}}}
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 101, "state": {"reported": current}},
        "current": {"version": 102, "state": {"reported": current, "desired": {"aiMode": 0}}},
    })
    assert policy.current_option == "Performance"


async def test_x42_accounts_do_not_share_reported_authority(hass: HomeAssistant) -> None:
    first, first_mqtt = _x42(hass)
    second, second_mqtt = _x42(hass)
    try:
        await _receive(first, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": _report()},
        })
        assert first.x42_paired("light-0", "heat")
        assert not second.x42_paired("light-0", "heat")
        with pytest.raises(ServiceValidationError):
            await second.async_set_x42("light-0", ("heat", "state"), 0)
        assert not second_mqtt.published and not first_mqtt.published
        await first.async_set_x42("light-0", ("heat", "state"), 0)
        assert len(first_mqtt.published) == 1 and not second_mqtt.published
    finally:
        await first.async_shutdown()
        await second.async_shutdown()


async def test_x42_unrelated_report_does_not_discard_delayed_light_ack(hass: HomeAssistant) -> None:
    coordinator, mqtt, (light,) = _setup(hass, model="VSCTLX42")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {
                "aiMode": 0, "light": {"mode": 0, "inPlan": 0, "lv": 25},
            }},
            "metadata": {"reported": {"light": {"lv": {"timestamp": 1000}}}},
        })
        await light.async_turn_on(brightness=148)
        token = mqtt.published[-1][1]["clientToken"]
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 102, "state": {"reported": {"algo": {"target": {"policy": 1}}}},
        })
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 101, "clientToken": token,
            "state": {"desired": {"light": {"mode": 0, "manu": {"lv": 58}}}},
            "metadata": {"desired": {"light": {"manu": {"lv": {"timestamp": 1010}}}}},
        })
        assert coordinator._pending_fields[("light-0", "light", "level")].accepted_version == 101
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 103, "state": {"reported": {"aiMode": 0, "light": {"mode": 0, "lv": 58}}},
            "metadata": {"reported": {"light": {"lv": {"timestamp": 1011}}}},
        })
        assert ("light-0", "light", "level") not in coordinator._pending_fields
        assert light.brightness == 148
    finally:
        await coordinator.async_shutdown()


async def test_x42_ble_product_change_requires_new_association(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"ble": {"p0": {"prod": 23}}}},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert not coordinator.x42_paired("light-0", "hmdf")
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"ble": {"p1": {"stat": 0}}}},
    })
    assert not coordinator.x42_paired("light-0", "heat")
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"ble": {"p0": {"stat": 1}}}},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert not mqtt.published


@pytest.mark.parametrize("association_timestamp", [1010, None])
async def test_x42_remapped_accessory_rejects_cached_full_read(
    x42: tuple[VivosunCoordinator, _Mqtt], association_timestamp: int | None,
) -> None:
    coordinator, mqtt = x42
    original = _report()
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": original},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1000}}}},
    })
    remapped = {**original, "ble": {"p0": {"stat": 1, "prod": 18}, "p2": {"stat": 1, "prod": 23}}}
    await _receive(coordinator, "thing-0", "update/documents", {
        "previous": {"version": 100, "state": {"reported": original}},
        "current": {"version": 101, "state": {"reported": remapped},
                    "metadata": {"reported": {"ble": {"p2": {"stat": {"timestamp": association_timestamp}}}}}},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 102, "state": {"reported": remapped},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1000}}}},
    })
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert not mqtt.published
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 103, "state": {"reported": remapped},
    })
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 104, "state": {"reported": remapped},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1011}}}},
    })
    if association_timestamp is None:
        assert coordinator.x42_value("light-0", ("heat", "state")) is None
        with pytest.raises(ServiceValidationError):
            await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
        assert not mqtt.published
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 105, "state": {"reported": {"heat": {"state": 1}}},
            "metadata": {"reported": {"heat": {"state": {"timestamp": 1011}}}},
        })
    assert coordinator.x42_value("light-0", ("heat", "state")) == 1
    await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    assert len(mqtt.published) == 1


async def test_x42_initial_partial_report_allows_first_paired_snapshot(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, _ = x42
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 100, "state": {"reported": {"aiMode": 1}},
    })
    assert not coordinator.x42_paired("light-0", "heat")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 101, "state": {"reported": _report()},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) == 1
    assert coordinator.x42_heater_limits("light-0") == (16, 28)


async def test_x42_reconnect_remap_does_not_restore_retired_accessory(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, _ = x42
    original = _report()
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": original},
        "metadata": {"reported": {"heat": {"state": {"timestamp": 1000}}}},
    })
    await coordinator._disconnect_mqtt_client()
    mqtt = _Mqtt()
    coordinator._mqtt_client = cast("object", mqtt)
    await coordinator._async_request_shadow_refresh("light-0")
    token = mqtt.published[-1][1]["clientToken"]
    remapped = {**original, "ble": {"p0": {"stat": 1, "prod": 18}, "p2": {"stat": 1, "prod": 23}}}
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 102, "clientToken": token, "state": {"reported": remapped},
        "metadata": {"reported": {"ble": {"p2": {"stat": {"timestamp": 1010}}},
                                  "heat": {"state": {"timestamp": 1000}}}},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) is None
    assert coordinator.x42_value("light-0", ("hmdf", "manu", "lv")) == 0
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_x42("light-0", ("heat", "state"), 0)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"heat": {"state": 1}}},
    })
    assert coordinator.x42_value("light-0", ("heat", "state")) == 1


async def test_x42_reconnect_product_change_requires_fresh_status(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, _ = x42
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
        "metadata": {"reported": {"ble": {"p0": {
            "prod": {"timestamp": 1000}, "stat": {"timestamp": 1000},
        }}}},
    })
    await coordinator._disconnect_mqtt_client()
    mqtt = _Mqtt()
    coordinator._mqtt_client = cast("object", mqtt)
    await coordinator._async_request_shadow_refresh("light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 102, "clientToken": mqtt.published[-1][1]["clientToken"],
        "state": {"reported": {**_report(), "ble": {"p0": {"prod": 23, "stat": 1}}}},
        "metadata": {"reported": {"ble": {"p0": {
            "prod": {"timestamp": 1020}, "stat": {"timestamp": 1000},
        }}}},
    })
    assert not coordinator.x42_paired("light-0", "heat")
    assert not coordinator.x42_paired("light-0", "hmdf")
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"ble": {"p0": {"stat": 1}}}},
        "metadata": {"reported": {"ble": {"p0": {"stat": {"timestamp": 1021}}}}},
    })
    assert coordinator.x42_paired("light-0", "heat")
    assert coordinator.x42_value("light-0", ("heat", "state")) is None


async def test_x42_heater_enforces_reported_temperature_limits(x42: tuple[VivosunCoordinator, _Mqtt]) -> None:
    coordinator, mqtt = x42
    heater = VivosunHeaterClimateEntity(coordinator, MockConfigEntry(domain=DOMAIN), "light-0", paired=True)
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    assert heater.min_temp == 16 and heater.max_temp == 28
    for value in (15, 29):
        with pytest.raises(ServiceValidationError):
            await heater.async_set_temperature(temperature=value)
        with pytest.raises(ServiceValidationError):
            await coordinator.async_set_x42("light-0", ("heat", "tTemp"), value)
    assert not mqtt.published
    await heater.async_set_temperature(temperature=26)
    assert mqtt.published[-1][1]["state"] == {"desired": {"heat": {"tTemp": 2600}}}
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"heat": {"maxTemp": 2400}}},
    })
    assert heater.max_temp == 24
    with pytest.raises(ServiceValidationError):
        await heater.async_set_temperature(temperature=25)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 102, "state": {"reported": {"heat": {"minTemp": 3000}}},
    })
    with pytest.raises(ServiceValidationError):
        await heater.async_set_temperature(temperature=26)
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 103, "state": {"reported": {"heat": {"minTemp": 1600, "maxTemp": None}}},
    })
    with pytest.raises(ServiceValidationError):
        await heater.async_set_temperature(temperature=26)
    assert len(mqtt.published) == 1


@pytest.mark.parametrize("connected", [None, 2, "1", 1.0, -6666])
async def test_x42_invalid_connection_retires_authority(
    x42: tuple[VivosunCoordinator, _Mqtt], connected: object,
) -> None:
    coordinator, mqtt = x42
    policy = VivosunX42AILevel(coordinator, "light-0")
    switch = VivosunX42AISwitch(coordinator, "light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 100, "state": {"reported": _report()},
    })
    await _receive(coordinator, "thing-0", "update/accepted", {
        "version": 101, "state": {"reported": {"connected": connected}},
    })
    assert not policy.available and not switch.available
    assert not coordinator.x42_paired("light-0", "heat")
    await coordinator._handle_mqtt_publish("topic/0/channel/app", b'{"bTemp": 2400}', 1)
    assert not policy.available and not switch.available
    with pytest.raises(ServiceValidationError):
        await policy.async_select_option("Eco")
    with pytest.raises(ServiceValidationError):
        await switch.async_turn_off()
    assert not mqtt.published
    await coordinator._async_request_shadow_refresh("light-0")
    await _receive(coordinator, "thing-0", "get/accepted", {
        "version": 102, "clientToken": mqtt.published[-1][1]["clientToken"],
        "state": {"reported": _report()},
    })
    assert policy.current_option == "Standard" and switch.is_on is True
