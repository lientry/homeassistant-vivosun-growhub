"""Synthetic VSeed protocol expectations independent of captured identifiers."""

import json
from datetime import UTC, datetime
from datetime import time as dt_time
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.vivosun_growhub.api import VivosunApiClient
from custom_components.vivosun_growhub.binary_sensor import (
    VivosunSeedHeaterBinarySensorEntity,
    VivosunSeedLowWaterBinarySensor,
    VivosunSeedPumpBinarySensor,
)
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.devices import infer_device_type
from custom_components.vivosun_growhub.models import AuthTokens, DeviceInfo, MqttRoute
from custom_components.vivosun_growhub.number import VivosunSeedSettingNumber
from custom_components.vivosun_growhub.select import VivosunSeedIrrigationModeSelect, VivosunSeedStageSelect
from custom_components.vivosun_growhub.sensor import (
    _VSEED_SENSORS,
    VivosunChannelSensorEntity,
    VivosunSeedIrrigationModeSensor,
    VivosunSeedLiveFanSensor,
    VivosunSeedLiveLightSensor,
)
from custom_components.vivosun_growhub.shadow import parse_reported_fragment, parse_shadow_document
from custom_components.vivosun_growhub.switch import VivosunSeedIrrigationSwitch, VivosunSeedStageSwitch
from custom_components.vivosun_growhub.time import VivosunSeedIrrigationStart
from custom_components.vivosun_growhub.vseed import command, parse_point_log, reported_seed, stage_name


def test_vseed_model_token_overrides_friendly_name() -> None:
    assert infer_device_type("Seed station", "VSSBS40") == "vseed"
    assert infer_device_type("Seed station", "UNKNOWN") == "unknown"


def test_vseed_scene_less_discovery_only_for_exact_model() -> None:
    api = VivosunApiClient(None)  # type: ignore[arg-type]
    entry = {"name": "Propagation", "deviceId": "device-1", "clientId": "id-VSSBS40-1", "topicPrefix": "thing/1"}
    device = api._parse_device_entry(entry, category_key="STORE", index=0)
    assert device is not None
    assert device.device_type == "vseed"
    assert device.supports_point_log is True
    assert api._parse_device_entry({**entry, "clientId": "id-VSSBS41-1"}, category_key="STORE", index=1) is None
    assert api._parse_device_entry({**entry, "topicPrefix": "thing/+"}, category_key="STORE", index=2) is None
    assert api._parse_device_entry({**entry, "clientId": "id-VSSBS40-thing+"}, category_key="STORE", index=3) is None


@pytest.mark.asyncio
async def test_vseed_point_log_omits_scene_id_without_changing_other_models() -> None:
    api = VivosunApiClient(None)  # type: ignore[arg-type]
    api._request_json = AsyncMock(return_value={"iotDataLogList": []})  # type: ignore[method-assign]
    tokens = AuthTokens("a", "b", "c", "d")
    device = DeviceInfo("device-1", 'VSSBS40', MqttRoute("id-VSSBS40-1", "thing/1"), "Seed", True, 0, "vseed")
    assert await api.get_point_log(tokens, device, start_time=1, end_time=2) == {
        "rTemp": None, "hTemp": None, "pTemp": None, "pHumi": None, "pVpd": None, "rssi": None,
    }
    first_payload = api._request_json.await_args.kwargs["json_body"]
    assert first_payload == {
        "deviceId": "device-1", "startTime": 1, "endTime": 2,
        "reportType": 0, "orderBy": "asc", "timeLevel": "ONE_MINUTE",
    }
    other = DeviceInfo("device-2", 'VSCTLY18', MqttRoute("id-VSCTLY18-1", "thing/2"), "Hub", True, 123, "controller")
    await api.get_point_log(tokens, other, start_time=1, end_time=2)
    assert api._request_json.await_args.kwargs["json_body"]["sceneId"] == 123


def test_seed_reported_state_is_not_stage_recipe_or_desired() -> None:
    report = parse_reported_fragment({"seed": {"state": 1, "curParams": {"lgtLv": 63}, "stage1": {"lgtLv": 100}}})
    assert report["reported_supported"]["seed"] == {"state": 1, "curParams": {"lgtLv": 63}, "stage1": {"lgtLv": 100}}
    partial = parse_reported_fragment({"seed": {"quickAct": {"waterTime": 0}}})
    assert partial["reported_supported"]["seed"] == {"quickAct": {"waterTime": 0}}


def test_shadow_parser_excludes_only_seed_from_desired_fallback() -> None:
    parsed = parse_shadow_document({"state": {"desired": {
        "seed": {"state": 3, "quickAct": {"waterTime": 600}},
        "light": {"manu": {"lv": 42}},
    }}})
    assert "seed" not in parsed["reported_supported"]
    assert parsed["light"]["level"] == 42


def test_vseed_scene_less_point_log_filters_and_uses_newest_sample() -> None:
    rows = [
        {"time": 1000, "rTemp": 2500, "pTemp": 2300, "pHumi": 6600, "pVpd": 120, "rssi": -55},
        {"time": 1010, "rTemp": 2550, "hTemp": 4162, "pTemp": 2400, "pHumi": -6666, "pVpd": 135, "rssi": -60},
        {"time": 9999, "rTemp": 9900},
    ]
    assert parse_point_log(rows, now=1020) == {
        "sample_time": 1010,
        "rTemp": 2550, "hTemp": 4162, "pTemp": 2400, "pHumi": None, "pVpd": 135, "rssi": -60,
    }


def test_vseed_point_log_never_invents_missing_values() -> None:
    missing = {"rTemp": None, "hTemp": None, "pTemp": None, "pHumi": None, "pVpd": None, "rssi": None}
    assert parse_point_log([{"time": 100, "rTemp": -6666, "pHumi": 10100}], now=130) == {
        **missing, "sample_time": 100,
    }
    assert parse_point_log([{"rTemp": 2100}], now=100) == missing
    assert parse_point_log([], now=100) == missing


def test_vseed_telemetry_entities_use_specific_root_and_dome_channels() -> None:
    coordinator = _coordinator({"lgtLv": 0, "curParams": {"lgtLv": 63}, "stage1": {"lgtLv": 100}})
    coordinator.data["sensors"] = {
        "device-1": {"rTemp": 2550, "hTemp": 4162, "pTemp": 2400, "pHumi": 6600, "pVpd": 135},
    }
    entry = MagicMock()
    entry.options = {}
    values = {
        desc.key: VivosunChannelSensorEntity(coordinator, entry, desc, "device-1").native_value
        for desc in _VSEED_SENSORS
    }
    assert values["seed_root_temperature"] == 25.5
    assert values["seed_heater_temperature"] == 41.62
    assert values["seed_dome_temperature"] == 24.0
    assert values["seed_dome_humidity"] == 66.0
    assert values["seed_vpd"] == 1.35
    # Capture event 31: physical light off while configured light intensity is 63.
    assert VivosunSeedLiveLightSensor(coordinator, "device-1").native_value == 0



def test_seed_fan_and_heater_levels_read_reported_actuator_state() -> None:
    coordinator = _coordinator({"lgtLv": 40, "dfanLv": 33, "heaterLv": 0, "curParams": {"lgtLv": 40}})
    fan = VivosunSeedLiveFanSensor(coordinator, "device-1")
    heater = VivosunSeedHeaterBinarySensorEntity(coordinator, "device-1")
    light = VivosunSeedLiveLightSensor(coordinator, "device-1")
    assert (fan.name, fan.native_value, fan.native_unit_of_measurement) == ("Current Fan Level", 33, "%")
    assert (heater.name, heater.is_on, heater.device_class) == ("Heater", False, "running")
    assert fan.unique_id == "vivosun_growhub_device-1_seed_current_fan_level"
    assert heater.unique_id == "vivosun_growhub_device-1_seed_heater"
    # Only 0 and 100 have been observed; any other positive level still means heating.
    for level, on in ((100, True), (1, True), (0, False)):
        assert VivosunSeedHeaterBinarySensorEntity(_coordinator({"heaterLv": level}), "device-1").is_on is on
    assert light.name == "Current Light Intensity"
    assert light.unique_id == "vivosun_growhub_device-1_seed_current_light_intensity"


@pytest.mark.parametrize("value", [None, -1, 101, True, "33", 33.0])
def test_seed_fan_and_heater_levels_reject_invalid_values(value: object) -> None:
    coordinator = _coordinator({"dfanLv": value, "heaterLv": value})
    assert VivosunSeedLiveFanSensor(coordinator, "device-1").native_value is None
    assert VivosunSeedHeaterBinarySensorEntity(coordinator, "device-1").is_on is None
    missing = _coordinator({"lgtLv": 40})
    assert VivosunSeedLiveFanSensor(missing, "device-1").native_value is None
    assert VivosunSeedHeaterBinarySensorEntity(missing, "device-1").is_on is None

def _real_coordinator(hass: HomeAssistant) -> VivosunCoordinator:
    coordinator = VivosunCoordinator(hass, object(), email="synthetic@example.test", password="unused")  # type: ignore[arg-type]
    coordinator._devices = [
        DeviceInfo("device-1", "VSSBS40", MqttRoute("id-VSSBS40-1", "thing/1"), "Seed", True, 0, "vseed")
    ]
    coordinator._all_devices = list(coordinator._devices)
    coordinator._build_topic_maps()
    coordinator.data = coordinator._build_state_snapshot()
    return coordinator


async def _receive_seed(coordinator: VivosunCoordinator, kind: str, document: dict[str, object]) -> None:
    topic = f"$aws/things/id-VSSBS40-1/shadow/{kind}"
    await coordinator._handle_mqtt_publish(topic, json.dumps(document).encode(), 1)


@pytest.mark.asyncio
async def test_real_mqtt_ingress_ignores_desired_ack_and_preserves_partial_report(
    hass: HomeAssistant,
) -> None:
    coordinator = _real_coordinator(hass)
    stage = VivosunSeedStageSelect(coordinator, "device-1")
    irrigation = VivosunSeedIrrigationSwitch(coordinator, "device-1")
    light = VivosunSeedLiveLightSensor(coordinator, "device-1")
    await _receive_seed(coordinator, "get/accepted", {"state": {"reported": {"seed": {
        "state": 1, "quickAct": {"waterTime": 0}, "stage1": {"lgtEn": 0},
        "lgtLv": 0, "curParams": {"lgtLv": 63},
    }}}})
    assert (stage.current_option, irrigation.is_on) == ("Germination", False)
    assert light.native_value == 0

    mqtt = MagicMock(is_connected=True)
    mqtt.publish = AsyncMock()
    coordinator._mqtt_client = mqtt
    await stage.async_select_option("Seedling")
    await irrigation.async_turn_on()
    assert [json.loads(call.args[1]) for call in mqtt.publish.await_args_list] == [
        {"state": {"desired": {"seed": {"state": 3}}}},
        {"state": {"desired": {"seed": {"quickAct": {"waterTime": 600}}}}},
    ]
    assert all(call.kwargs["qos"] == 1 for call in mqtt.publish.await_args_list)
    assert (stage.current_option, irrigation.is_on) == ("Germination", False)

    # A request acknowledgement must never masquerade as a reported state.
    await _receive_seed(coordinator, "update/accepted", {"state": {"desired": {"seed": {
        "state": 3, "quickAct": {"waterTime": 600}, "stage1": {"lgtEn": 1}, "lgtLv": 63,
    }}}})
    assert (stage.current_option, irrigation.is_on) == ("Germination", False)
    assert light.native_value == 0
    assert reported_seed(coordinator, "device-1")["stage1"] == {"lgtEn": 0}

    # Captured empty-tank refusal updates only quick irrigation and fault status.
    await _receive_seed(coordinator, "update/documents", {
        "state": {"desired": {"seed": {"quickAct": {"waterTime": 600}}}},
        "current": {"state": {"reported": {"seed": {"quickAct": {"waterTime": 0}, "lackWater": 2}}}},
    })
    assert (stage.current_option, irrigation.is_on) == ("Germination", False)
    assert light.native_value == 0
    assert irrigation.extra_state_attributes["water_warning_code"] == 2

    await _receive_seed(coordinator, "update/accepted", {"state": {"reported": {"seed": {
        "state": 3, "quickAct": {"waterTime": 600},
    }}}})
    assert (stage.current_option, irrigation.is_on) == ("Seedling", True)
    await _receive_seed(coordinator, "update/accepted", {"state": {"desired": {"seed": {
        "quickAct": {"waterTime": 0},
    }}}})
    assert irrigation.is_on is True
    await _receive_seed(coordinator, "update/documents", {"current": {"state": {"reported": {
        "seed": {"quickAct": {"waterTime": 0}},
    }}}})
    assert (stage.current_option, irrigation.is_on) == ("Seedling", False)



@pytest.mark.asyncio
async def test_real_mqtt_ingress_replays_captured_fan_and_heater_runs(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    fan = VivosunSeedLiveFanSensor(coordinator, "device-1")
    heater = VivosunSeedHeaterBinarySensorEntity(coordinator, "device-1")
    light = VivosunSeedLiveLightSensor(coordinator, "device-1")
    cur_params = {"tTemp": 2500, "tHumi": 8000, "lgtLv": 40}
    await _receive_seed(coordinator, "get/accepted", {"state": {"reported": {"seed": {
        "state": 2, "lgtLv": 40, "dfanLv": 0, "heaterLv": 0, "wtpumpLv": 0, "curParams": cur_params,
    }}}})
    assert (fan.native_value, heater.is_on, light.native_value) == (0, False, 40)

    # Synthetic desired-only acknowledgement: a request must not move the reported level.
    await _receive_seed(coordinator, "update/accepted", {"state": {"desired": {"seed": {"dfanLv": 50}}}})
    assert fan.native_value == 0

    for level in (33, 30, 0):
        await _receive_seed(coordinator, "update/accepted", {"state": {
            "reported": {"seed": {"dfanLv": level}}, "desired": {"seed": {"dfanLv": level}},
        }})
        assert (fan.native_value, heater.is_on, light.native_value) == (level, False, 40)
    assert reported_seed(coordinator, "device-1")["curParams"] == cur_params

    await _receive_seed(coordinator, "update/accepted", {"state": {
        "reported": {"seed": {"stage2": {"tHumi": 7500}, "curParams": {"tHumi": 7500}, "dfanLv": 38}},
        "desired": {"seed": {"curParams": {"tHumi": 7500}, "dfanLv": 38}},
    }})
    assert fan.native_value == 38
    for level in (32, 30, 0):
        await _receive_seed(coordinator, "update/documents", {"current": {"state": {"reported": {
            "seed": {"dfanLv": level},
        }}}})
        assert (fan.native_value, heater.is_on) == (level, False)

    for target, level in ((2600, 100), (2500, 100), (2400, 0)):
        reported: dict[str, object] = {"stage2": {"tTemp": target}, "curParams": {"tTemp": target}}
        if target != 2500:
            reported["heaterLv"] = level
        await _receive_seed(coordinator, "update/accepted", {"state": {"reported": {"seed": reported}}})
        assert (fan.native_value, heater.is_on, light.native_value) == (0, level == 100, 40)
        assert reported_seed(coordinator, "device-1")["curParams"] == {**cur_params, "tHumi": 7500, "tTemp": target}

@pytest.mark.asyncio
async def test_real_mqtt_ingress_desired_only_initial_seed_is_unknown(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "update/accepted", {"state": {"desired": {"seed": {
        "state": 1, "quickAct": {"waterTime": 600},
    }}}})
    assert VivosunSeedStageSelect(coordinator, "device-1").current_option is None
    assert VivosunSeedIrrigationSwitch(coordinator, "device-1").is_on is None


@pytest.mark.asyncio
async def test_vseed_ingress_change_does_not_modify_controller_desired_fallback(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    coordinator._devices = [
        DeviceInfo("device-2", "VSCTLY18", MqttRoute("id-VSCTLY18-1", "thing/2"), "Hub", True, 100, "controller")
    ]
    coordinator._build_topic_maps()
    await coordinator._handle_mqtt_publish(
        "$aws/things/id-VSCTLY18-1/shadow/update/accepted",
        json.dumps({"state": {"desired": {"light": {"manu": {"lv": 42}}}}}).encode(),
        1,
    )
    assert coordinator.data["shadows"]["device-2"]["light"]["level"] == 42


@pytest.mark.asyncio
async def test_real_api_coordinator_poll_invalidates_only_vseed_readings(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    coordinator._tokens = AuthTokens("a", "b", "c", "d")
    api = VivosunApiClient(None)  # type: ignore[arg-type]
    timestamp = int(datetime.now(tz=UTC).timestamp())
    api._request_json = AsyncMock(side_effect=[  # type: ignore[method-assign]
        {"iotDataLogList": [
            {"time": timestamp - 2, "rTemp": 2500, "hTemp": 3482, "pTemp": 2300, "pHumi": 7000, "pVpd": 120},
        ]},
        {"iotDataLogList": [{"time": timestamp - 1, "rTemp": -6666, "hTemp": -6666, "pTemp": 2400, "pVpd": -6666}]},
        {"iotDataLogList": []},
        {"iotDataLogList": [{"time": timestamp, "pTemp": 2450}]},
    ])
    coordinator._api = api
    entry = MagicMock(options={})

    def values() -> dict[str, float | None]:
        coordinator.data = coordinator._build_state_snapshot()
        return {
            desc.key: VivosunChannelSensorEntity(coordinator, entry, desc, "device-1").native_value
            for desc in _VSEED_SENSORS
        }

    coordinator._sensor_states["other-device"] = {"inTemp": 2100}
    await coordinator._refresh_point_log()
    assert values() == {
        "seed_root_temperature": 25.0, "seed_heater_temperature": 34.82, "seed_dome_temperature": 23.0,
        "seed_dome_humidity": 70.0, "seed_vpd": 1.2,
    }
    await coordinator._refresh_point_log()
    assert values() == {
        "seed_root_temperature": None, "seed_heater_temperature": None, "seed_dome_temperature": 24.0,
        "seed_dome_humidity": None, "seed_vpd": None,
    }
    await coordinator._refresh_point_log()
    assert all(value is None for value in values().values())
    await coordinator._refresh_point_log()
    assert values()["seed_dome_temperature"] == 24.5
    assert coordinator._sensor_states["other-device"] == {"inTemp": 2100}


@pytest.mark.parametrize(("path", "value", "expected"), [
    (("state",), 2, {"state": 2}),
    (("quickAct", "waterTime"), 600, {"quickAct": {"waterTime": 600}}),
    (("quickAct", "waterTime"), 0, {"quickAct": {"waterTime": 0}}),
    (("stage1", "lgtLv"), 63, {"stage1": {"lgtLv": 63}}),
    (("stage2", "pumpMode"), 2, {"stage2": {"pumpMode": 2}}),
    (("stage1", "lgtOnDur"), 43260, {"stage1": {"lgtOnDur": 43260}}),
    (("stage1", "lgtOnDur"), 85380, {"stage1": {"lgtOnDur": 85380}}),
    (("stage2", "pumpDailyRuns"), 3, {"stage2": {"pumpDailyRuns": 3}}),
    (("stage3", "pumpOnTime"), 19800, {"stage3": {"pumpOnTime": 19800}}),
])
def test_command_matches_single_field_seed_shadow(
    path: tuple[str, ...], value: int, expected: dict[str, object]
) -> None:
    assert command(path, value) == {"state": {"desired": {"seed": expected}}}


@pytest.mark.parametrize(("path", "value"), [
    (("state",), 4), (("state",), True), (("quickAct", "waterTime"), 30),
    (("stage1", "lgtLv"), 24), (("stage1", "lgtLv"), 101),
    (("stage5", "pumpMode"), 1), (("stage2", "pumpMode"), 3),
    (("stage1", "lgtOnDur"), 86401), (("stage1", "lgtOnTime"), 21600),
    (("stage1", "pumpDailyRuns"), 0), (("stage1", "pumpDailyRuns"), 5), (("stage1", "pumpOnTime"), 86400),
    (("stage1", "pumpOnDur"), 600),
])
def test_unsupported_seed_commands_are_rejected(path: tuple[str, ...], value: int) -> None:
    with pytest.raises(ValueError):
        command(path, value)


def test_stage_labels_are_product_vocabulary() -> None:
    assert [stage_name(value) for value in range(4)] == ["Standby", "Germination", "Rooting", "Seedling"]


def _coordinator(seed: dict[str, object]) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = {"shadows": {"device-1": {"reported_supported": {"seed": seed}}}}
    coordinator.async_publish_shadow_update = AsyncMock()
    return coordinator


@pytest.mark.asyncio
async def test_stage_select_uses_reported_state_and_exact_command() -> None:
    coordinator = _coordinator({"state": 1, "stage2": {"lgtLv": 55}})
    entity = VivosunSeedStageSelect(coordinator, "device-1")
    assert entity.current_option == "Germination"
    coordinator.is_mqtt_connected = False
    assert entity.available is False
    coordinator.is_mqtt_connected = True
    await entity.async_select_option("Rooting")
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"state": 2}}}}, device_id="device-1", qos=1
    )
    assert entity.current_option == "Germination"


@pytest.mark.asyncio
async def test_quick_irrigation_is_reported_not_optimistic() -> None:
    coordinator = _coordinator({"quickAct": {"waterTime": 0}, "lackWater": 2})
    entity = VivosunSeedIrrigationSwitch(coordinator, "device-1")
    assert entity.is_on is False
    await entity.async_turn_on()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"quickAct": {"waterTime": 600}}}}}, device_id="device-1", qos=1
    )
    assert entity.is_on is False
    await entity.async_turn_off()
    assert coordinator.async_publish_shadow_update.await_args_list[-1].kwargs == {"device_id": "device-1", "qos": 1}
    last_payload = coordinator.async_publish_shadow_update.await_args_list[-1].args[0]
    assert last_payload["state"]["desired"]["seed"] == {"quickAct": {"waterTime": 0}}


@pytest.mark.asyncio
async def test_stage_setting_reads_stored_recipe_and_writes_only_that_stage() -> None:
    coordinator = _coordinator({"state": 1, "curParams": {"lgtLv": 63}, "stage2": {"lgtLv": 80}})
    entity = VivosunSeedSettingNumber(coordinator, "device-1", 2, "lgtLv")
    assert entity.native_value == 80
    await entity.async_set_native_value(75)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"stage2": {"lgtLv": 75}}}}}, device_id="device-1", qos=1
    )
    assert entity.native_value == 80


@pytest.mark.asyncio
async def test_stage_light_duration_accepts_captured_seconds_not_light_start_time() -> None:
    coordinator = _coordinator({"stage1": {"lgtOnDur": 43260, "lgtOnTime": 0}})
    entity = VivosunSeedSettingNumber(coordinator, "device-1", 1, "lgtOnDur")
    assert entity.name == "Germination Light Duration"
    assert entity.native_unit_of_measurement == "s"
    assert (entity.native_min_value, entity.native_max_value, entity.native_step) == (0, 86400, 1)
    assert entity.native_value == 43260
    await entity.async_set_native_value(85380)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"stage1": {"lgtOnDur": 85380}}}}}, device_id="device-1", qos=1
    )
    assert entity.native_value == 43260
    with pytest.raises(ValueError):
        VivosunSeedSettingNumber(coordinator, "device-1", 1, "lgtOnTime")


@pytest.mark.asyncio
async def test_stage_light_enable_is_stored_setting_not_live_light_state() -> None:
    coordinator = _coordinator({"curParams": {"lgtEn": 1}, "stage1": {"lgtEn": 0}})
    entity = VivosunSeedStageSwitch(coordinator, "device-1", 1, "lgtEn")
    assert entity.is_on is False
    await entity.async_turn_on()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"stage1": {"lgtEn": 1}}}}}, device_id="device-1", qos=1
    )
    assert entity.is_on is False


_CAPTURED_SEED = {
    "state": 2, "wtpumpLv": 0,
    "curParams": {"pumpEn": 1, "pumpMode": 2, "pumpOnTime": 19800, "pumpOnDur": 600, "pumpDailyRuns": 3},
    "stage1": {"pumpMode": 2, "pumpOnTime": 28800, "pumpOnDur": 600, "pumpDailyRuns": 4},
    "stage2": {"pumpMode": 2, "pumpOnTime": 19800, "pumpOnDur": 600, "pumpDailyRuns": 3},
    "stage3": {"pumpMode": 1, "pumpOnTime": 23400, "pumpOnDur": 600, "pumpDailyRuns": 1},
}


@pytest.mark.asyncio
async def test_irrigation_mode_select_reads_stage_and_writes_captured_command() -> None:
    coordinator = _coordinator(_CAPTURED_SEED)
    rooting = VivosunSeedIrrigationModeSelect(coordinator, "device-1", 2)
    seedling = VivosunSeedIrrigationModeSelect(coordinator, "device-1", 3)
    assert rooting.name == "Rooting Irrigation Mode"
    assert rooting.options == ["Light-Dependent", "Custom Schedule"]
    assert rooting.current_option == "Custom Schedule"
    assert seedling.current_option == "Light-Dependent"
    await rooting.async_select_option("Light-Dependent")
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"seed": {"stage2": {"pumpMode": 1}}}}}, device_id="device-1", qos=1
    )
    assert rooting.current_option == "Custom Schedule"
    with pytest.raises(ServiceValidationError):
        await rooting.async_select_option("Auto")


def test_irrigation_mode_sensor_reflects_active_stage_parameters() -> None:
    entity = VivosunSeedIrrigationModeSensor(_coordinator(_CAPTURED_SEED), "device-1")
    assert entity.native_value == "Custom Schedule"
    assert entity.extra_state_attributes == {
        "stage": "Rooting", "irrigation_enabled": True, "start_time": "05:30",
        "duration_seconds": 600, "runs_per_day": 3,
    }
    assert VivosunSeedIrrigationModeSensor(_coordinator({}), "device-1").native_value is None


@pytest.mark.parametrize(("start", "shown"), [(19800, "05:30"), (19859, "05:30:59"), (86400, None), (None, None)])
def test_irrigation_mode_start_time_keeps_seconds(start: int | None, shown: str | None) -> None:
    seed = {"curParams": {} if start is None else {"pumpOnTime": start}}
    attributes = VivosunSeedIrrigationModeSensor(_coordinator(seed), "device-1").extra_state_attributes
    assert attributes["start_time"] == shown


@pytest.mark.parametrize(
    ("level", "expected"), [(0, False), (100, True), (None, None), (-1, None), (101, None), (True, None)]
)
# Captured during Quick Irrigation: reported seed {"quickAct": {"waterTime": 600}, "wtpumpLv": 100}.
def test_water_pump_binary_sensor_uses_reported_level(level: object, expected: bool | None) -> None:
    seed = {} if level is None else {"wtpumpLv": level}
    assert VivosunSeedPumpBinarySensor(_coordinator(seed), "device-1").is_on is expected


@pytest.mark.parametrize(
    ("seed", "running", "circulation"),
    [
        # Captured overnight: heaterLv 100 with wtpumpLv pulsing 100 for 15 s every minute, no schedule change.
        ({"wtpumpLv": 100, "heaterLv": 100}, True, True),
        ({"wtpumpLv": 0, "heaterLv": 100}, False, False),
        # Captured scheduled run at pumpOnTime 05:30 for pumpOnDur 600 with the heater off.
        ({"wtpumpLv": 100, "heaterLv": 0}, True, False),
        # Overlap, not cause: Quick Irrigation during heating reads as circulation too.
        ({"wtpumpLv": 100, "heaterLv": 100, "quickAct": {"waterTime": 600}}, True, True),
        ({"wtpumpLv": 100}, True, None),
        ({"heaterLv": 100}, None, None),
    ],
)
def test_water_pump_reports_heater_circulation_separately(
    seed: dict[str, int], running: bool | None, circulation: bool | None
) -> None:
    entity = VivosunSeedPumpBinarySensor(_coordinator(seed), "device-1")
    assert entity.is_on is running
    assert entity.extra_state_attributes == {"pump_level": seed.get("wtpumpLv"), "heating_circulation": circulation}


@pytest.mark.asyncio
async def test_irrigation_schedule_entities_write_only_their_stage() -> None:
    coordinator = _coordinator(_CAPTURED_SEED)
    start = VivosunSeedIrrigationStart(coordinator, "device-1", 1)
    assert start.name == "Germination Irrigation Start"
    assert start.native_value == dt_time(8, 0)
    await start.async_set_value(dt_time(6, 15))
    runs = VivosunSeedSettingNumber(coordinator, "device-1", 2, "pumpDailyRuns")
    assert (runs.name, runs.native_value) == ("Rooting Irrigation Runs Per Day", 3)
    assert (runs.native_min_value, runs.native_max_value, runs.native_step) == (1, 4, 1)
    await runs.async_set_native_value(4)
    with pytest.raises(ValueError):
        VivosunSeedSettingNumber(coordinator, "device-1", 3, "pumpOnDur")
    calls = coordinator.async_publish_shadow_update.await_args_list
    assert [call.args[0]["state"]["desired"]["seed"] for call in calls] == [
        {"stage1": {"pumpOnTime": 22500}}, {"stage2": {"pumpDailyRuns": 4}},
    ]


@pytest.mark.parametrize(
    ("seed", "expected"),
    [
        # Captured: lackWater 0 -> 1 about 19 s into a Quick Irrigation from a nearly empty tank,
        # still 1 after stop and refill, reset to 0 as the next run started.
        ({"lackWater": 0, "wtpumpLv": 0}, False),
        ({"lackWater": 1, "wtpumpLv": 100}, True),
        ({"lackWater": 1, "wtpumpLv": 0}, True),
        ({}, None),
        ({"lackWater": -1}, None),
        ({"lackWater": True}, None),
    ],
)
def test_low_water_binary_sensor_reads_reported_lack_water(seed: dict[str, object], expected: bool | None) -> None:
    entity = VivosunSeedLowWaterBinarySensor(_coordinator(seed), "device-1")
    assert entity.is_on is expected
    assert entity.extra_state_attributes == {"water_warning_code": seed.get("lackWater")}
