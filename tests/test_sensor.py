"""Tests for Vivosun sensor platform."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import pytest
from discovery_stubs import DiscoveryCoordinatorStub
from homeassistant.components.sensor import SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, UnitSystem
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub import sensor as sensor_module
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.devices import model_from_client_id
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData
from custom_components.vivosun_growhub.sensor import (
    VivosunChannelSensorEntity,
    async_setup_entry,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytest import MonkeyPatch

_DEV_ID = "dev-1"


class _StubCoordinator(DiscoveryCoordinatorStub):
    def __init__(
        self,
        *,
        device_type: str = "controller",
        client_id: str = "vivosun-VSCTLE42A-acc-dev-1",
    ) -> None:
        self.data: dict[str, object] = {}
        self._device = DeviceInfo(
            device_id=_DEV_ID,
            model=model_from_client_id(client_id),
            mqtt_route=MqttRoute(client_id, "prefix"),
            name="GrowHub",
            online=True,
            scene_id=66078,
            device_type=device_type,
        )
        self.is_mqtt_connected = True

    @property
    def device(self) -> DeviceInfo:
        return self._device

    @property
    def devices(self) -> list[DeviceInfo]:
        return [self._device]

    def get_device(self, device_id: str) -> DeviceInfo | None:
        if device_id == self._device.device_id:
            return self._device
        return None

    def async_add_listener(self, callback: object, context: object | None = None) -> object:
        """Register native platform entities without live coordinator updates."""
        return lambda: None


async def test_sensor_setup_creates_eight_physical_entities(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert len(added) == 8
    assert {entity.unique_id for entity in added} == {
        f"vivosun_growhub_{_DEV_ID}_inTemp",
        f"vivosun_growhub_{_DEV_ID}_inHumi",
        f"vivosun_growhub_{_DEV_ID}_inVpd",
        f"vivosun_growhub_{_DEV_ID}_outTemp",
        f"vivosun_growhub_{_DEV_ID}_outHumi",
        f"vivosun_growhub_{_DEV_ID}_outVpd",
        f"vivosun_growhub_{_DEV_ID}_coreTemp",
        f"vivosun_growhub_{_DEV_ID}_rssi",
    }


async def test_sensor_setup_creates_curing_box_telemetry_entities(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator(device_type="curing_box")
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert {entity.unique_id for entity in added} == {
        f"vivosun_growhub_{_DEV_ID}_pTemp",
        f"vivosun_growhub_{_DEV_ID}_pHumi",
        f"vivosun_growhub_{_DEV_ID}_pVpd",
        f"vivosun_growhub_{_DEV_ID}_outTemp",
        f"vivosun_growhub_{_DEV_ID}_outHumi",
        f"vivosun_growhub_{_DEV_ID}_outVpd",
        f"vivosun_growhub_{_DEV_ID}_coreTemp",
        f"vivosun_growhub_{_DEV_ID}_rssi",
    }


async def test_sensor_values_scale_and_map_correctly(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {
        "sensors": {
            _DEV_ID: {
                "probe_temperature": 2345,
                "probe_humidity": 6012,
                "probe_vpd": 145,
                "built_in_temperature": 1876,
                "built_in_humidity": 5234,
                "built_in_vpd": 98,
                "coreTemp": 3839,
                "rssi": -35,
            },
        },
        "shadows": {_DEV_ID: {"connection": {"connected": True}}},
    }

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)
    entity_by_unique_id = {entity.unique_id: entity for entity in added}

    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inTemp"].native_value == 23.45
    assert (
        entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inTemp"].native_unit_of_measurement
        == UnitOfTemperature.CELSIUS
    )

    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inHumi"].native_value == 60.12
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inHumi"].native_unit_of_measurement == PERCENTAGE

    inside_vpd = entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inVpd"]
    assert inside_vpd.native_value == 1.45
    assert inside_vpd.device_class is None
    assert inside_vpd.state_class == SensorStateClass.MEASUREMENT
    assert inside_vpd.native_unit_of_measurement == "kPa"
    assert inside_vpd.extra_state_attributes == {"quantity": "vpd", "source": "reported"}

    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outTemp"].native_value == 18.76
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outHumi"].native_value == 52.34
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outVpd"].native_value == 0.98
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_coreTemp"].native_value == 38.39
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_rssi"].native_value == -35.0


async def test_sensor_vpd_fallback_from_temperature_and_humidity(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, object(), email="offline@example.com", password="unused")
    coordinator._devices = [_StubCoordinator(client_id="vivosun-VSCTL001-acc-dev-1").device]
    coordinator._build_topic_maps()
    topic = "prefix/channel/app"
    await coordinator._handle_mqtt_publish(topic, b'{"inTemp":2500,"inHumi":6000,"outTemp":2000,"outHumi":5000}', 1)
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={"temp_unit": "fahrenheit"})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=cast("object", coordinator)
    )
    added: list[VivosunChannelSensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    inside = next(e for e in added if e.unique_id.endswith("_inVpd"))
    outside = next(e for e in added if e.unique_id.endswith("_outVpd"))

    # FAO-56 saturation vapor pressure: 25 C / 60% RH ~= 1.27 kPa;
    # 20 C / 50% RH ~= 1.17 kPa. Fahrenheit display must not change VPD.
    assert inside.native_value == 1.27
    assert outside.native_value == 1.17
    assert inside.extra_state_attributes == {"quantity": "vpd", "source": "computed"}

    await coordinator._handle_mqtt_publish(topic, b'{"inVpd":0}', 1)
    assert inside.native_value == 0.0
    assert inside.extra_state_attributes == {"quantity": "vpd", "source": "reported"}

    await coordinator._handle_mqtt_publish(topic, b'{"inVpd":-6666,"inHumi":-6666}', 1)
    assert inside.native_value is None
    assert inside.extra_state_attributes == {"quantity": "vpd", "source": "unavailable"}
    await coordinator.async_shutdown()


async def test_sensor_e42a_plus_uses_physical_roles_with_legacy_ids(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator(client_id="vivosun-VSCTLE42AP-acc-dev-1")
    coordinator.data = {
        "sensors": {
            _DEV_ID: {
                "built_in_temperature": 2345,
                "built_in_humidity": 6012,
                "built_in_vpd": 145,
                "probe_temperature": 1876,
                "probe_humidity": 5234,
                "probe_vpd": 98,
            },
        },
        "shadows": {_DEV_ID: {"connection": {"connected": True}}},
    }

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)
    entity_by_unique_id = {entity.unique_id: entity for entity in added}

    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inTemp"].native_value == 18.76
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inHumi"].native_value == 52.34
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inVpd"].native_value == 0.98
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outTemp"].native_value == 23.45
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outHumi"].native_value == 60.12
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outVpd"].native_value == 1.45
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_inTemp"].name == "Probe Temperature"
    assert entity_by_unique_id[f"vivosun_growhub_{_DEV_ID}_outTemp"].name == "Built-in Temperature"


async def test_sensor_normalized_sentinel_none_maps_to_unavailable(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {
        "sensors": {
            _DEV_ID: {
                "probe_temperature": None,
                "probe_humidity": None,
                "probe_vpd": None,
                "built_in_temperature": None,
                "built_in_humidity": None,
                "built_in_vpd": None,
                "coreTemp": None,
                "rssi": None,
            },
        },
    }

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert all(
        entity.native_value is None
        for entity in added
        if not entity.unique_id.startswith("vivosun_growhub_dev-1_plan_")
    )


async def test_sensor_ignores_stale_unit_option_and_keeps_celsius_native(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {"sensors": {_DEV_ID: {"probe_temperature": 2500, "built_in_temperature": 1000}}}

    celsius_entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={"temp_unit": "celsius"})
    celsius_runtime = RuntimeData(entry_id=celsius_entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[celsius_entry.entry_id] = celsius_runtime

    celsius_entities: list[VivosunChannelSensorEntity] = []

    def _add_celsius(entities: list[VivosunChannelSensorEntity]) -> None:
        celsius_entities.extend(entities)

    await async_setup_entry(hass, celsius_entry, _add_celsius)
    in_temp_c = next(entity for entity in celsius_entities if entity.unique_id.endswith("_inTemp"))
    assert in_temp_c.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert in_temp_c.native_value == 25.0
    assert in_temp_c.suggested_unit_of_measurement is None

    fahrenheit_entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={"temp_unit": "fahrenheit"})
    fahrenheit_runtime = RuntimeData(entry_id=fahrenheit_entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[fahrenheit_entry.entry_id] = fahrenheit_runtime

    fahrenheit_entities: list[VivosunChannelSensorEntity] = []

    def _add_fahrenheit(entities: list[VivosunChannelSensorEntity]) -> None:
        fahrenheit_entities.extend(entities)

    await async_setup_entry(hass, fahrenheit_entry, _add_fahrenheit)
    in_temp_f = next(entity for entity in fahrenheit_entities if entity.unique_id.endswith("_inTemp"))
    assert in_temp_f.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert in_temp_f.native_value == 25.0


@pytest.mark.parametrize(
    ("units", "expected", "unit"),
    [(METRIC_SYSTEM, 25.0, "°C"), (US_CUSTOMARY_SYSTEM, 77.0, "°F")],
)
async def test_native_sensor_platform_uses_home_assistant_display_units(
    hass: HomeAssistant, units: UnitSystem, expected: float, unit: str,
) -> None:
    hass.config.units = units
    coordinator = _StubCoordinator()
    coordinator.data = {"sensors": {_DEV_ID: {"probe_temperature": 2500}}}
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={"temp_unit": "fahrenheit"})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=cast("object", coordinator),
    )
    added: list[VivosunChannelSensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    entity = next(item for item in added if item.unique_id == f"vivosun_growhub_{_DEV_ID}_inTemp")
    assert entity.native_value == 25.0
    assert entity.native_unit_of_measurement == UnitOfTemperature.CELSIUS
    assert await async_setup_component(hass, "sensor", {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="sensor",
        platform_name="vivosun_growhub", platform=None,
        scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    try:
        await platform.async_add_entities([entity])
        await hass.async_block_till_done()
        assert entity.entity_id is not None
        state = hass.states.get(entity.entity_id)
        assert state is not None
        assert float(state.state) == expected
        assert state.attributes["unit_of_measurement"] == unit
        assert entity.unique_id == f"vivosun_growhub_{_DEV_ID}_inTemp"
    finally:
        await platform.async_reset()


def test_compute_light_schedule_handles_wraparound_window(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 21 * 3600)
    content = {
        "light": {
            "spec": 0,
            "slot": [
                {"time": 0, "level": 25},
                {"time": 20 * 3600, "level": 25},
                {"time": 8 * 3600, "level": 0},
            ],
        }
    }

    info = sensor_module._compute_light_schedule(content)
    assert info["state"] == "on"
    assert info["remaining_hours"] == 11.0
    assert info["remaining_label"] == "11.0h until off"


def test_compute_light_schedule_handles_wraparound_off_period(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 17 * 3600)
    content = {
        "light": {
            "spec": 0,
            "slot": [
                {"time": 0, "level": 25},
                {"time": 20 * 3600, "level": 25},
                {"time": 8 * 3600, "level": 0},
            ],
        }
    }

    info = sensor_module._compute_light_schedule(content)
    assert info["state"] == "off"
    assert info["remaining_hours"] == 3.0
    assert info["remaining_label"] == "3.0h until on"


def test_compute_light_schedule_uses_local_time_semantics(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 18 * 3600)
    content = {
        "light": {
            "spec": 0,
            "slot": [
                {"time": 12 * 3600, "level": 25},
                {"time": 18 * 3600, "level": 0},
            ],
        }
    }

    info = sensor_module._compute_light_schedule(content)
    assert info["state"] == "off"
    assert info["remaining_hours"] == 18.0
    assert info["remaining_label"] == "18.0h until on"


def test_compute_light_schedule_small_wire_seconds_do_not_become_minutes(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: (19 * 3600) + (26 * 60))
    content = {
        "light": {
            "spec": 0,
            "slot": [
                {"time": 0, "level": 29},
                {"time": 20 * 60, "level": 0},
            ],
        }
    }

    info = sensor_module._compute_light_schedule(content)
    assert info["state"] == "off"
    assert (info["on_time"], info["off_time"], info["on_hours"]) == ("00:00", "00:20", 0.3)
    assert info["remaining_hours"] == 4.6
    assert info["remaining_label"] == "4.6h until on"


def test_compute_light_schedule_second_based_slots(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: (19 * 3600) + (26 * 60))
    content = {
        "light": {
            "spec": 0,
            "slot": [
                {"time": 0, "level": 29},
                {"time": 20 * 3600, "level": 0},
            ],
        }
    }

    info = sensor_module._compute_light_schedule(content)
    assert info["state"] == "on"
    assert info["remaining_hours"] == 0.6
    assert info["remaining_label"] == "0.6h until off"


def test_compute_fan_schedule_selects_active_auto_slot(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 7 * 3600)
    content = {
        "dfan": {
            "slot": [
                {"time": 0, "mode": 0, "level": 0},
                {"time": 6 * 3600, "mode": 2, "lvMin": 30, "lvMax": 100, "tMax": 2667},
                {"time": 12 * 3600, "mode": 0, "level": 0},
            ]
        }
    }

    info = sensor_module._compute_fan_schedule(content, "dfan")
    assert info["mode"] == "auto"
    assert info["standby_speed"] == 10
    assert info["standby_status"] == "S1"
    assert info["trigger_speed"] == 100
    assert info["temperature_max"] == 26.67
    assert info["slot_time"] == "06:00"
    assert info["next_time"] == "12:00"
    assert sensor_module._recipe_device_label("fan", info) == "Auto Standby S1"


def test_compute_fan_schedule_keeps_explicit_midnight_manual_speed(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 2 * 3600)
    content = {
        "dfan": {
            "slot": [
                {"time": 0, "mode": 0, "level": 30},
                {"time": 6 * 3600, "mode": 2, "lvMin": 30, "lvMax": 100},
                {"time": 12 * 3600, "mode": 0, "level": 0},
                {"time": 18 * 3600, "mode": 0, "level": 30},
            ]
        }
    }

    info = sensor_module._compute_fan_schedule(content, "dfan")
    assert info["mode"] == "manual"
    assert info["level"] == 10
    assert info["slot_time"] == "00:00"
    assert info["next_time"] == "06:00"


def test_compute_recipe_device_schedule_auto_humidifier(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 7 * 3600)
    content = {
        "hmdf": {
            "slot": [
                {"time": 0, "mode": 2, "lvOn": 100, "tHumi": 5500},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "hmdf")
    assert info["state"] == "auto"
    assert info["target_humidity"] == 55.0
    assert sensor_module._recipe_device_label("humidifier", info) == "Auto Humidity-based"


def test_compute_recipe_device_schedule_auto_humidifier_vpd(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 7 * 3600)
    content = {
        "hmdf": {
            "slot": [
                {"time": 0, "mode": 2, "lvOn": 80, "tVpd": 100, "vpdSwit": 1},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "hmdf")
    assert info["state"] == "auto"
    assert info["control_basis"] == "vpd"
    assert info["target_vpd"] == 1.0
    assert sensor_module._recipe_device_label("humidifier", info) == "Auto VPD-based"


def test_compute_recipe_device_schedule_single_slot_wraps_next_time(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 7 * 3600)
    content = {
        "dhmdf": {
            "slot": [
                {"time": 0, "mode": 2, "state": 1, "tHumi": 6000},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "dhmdf")
    assert info["state"] == "auto"
    assert info["target_humidity"] == 60.0
    assert info["slot_time"] == "00:00"
    assert info["next_time"] == "00:00"


def test_compute_recipe_device_schedule_cycle_drip(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 90 * 60)
    content = {
        "drip": {
            "slot": [
                {"time": 0, "mode": 0, "level": 0},
                {"time": 3600, "mode": 1, "level": 100, "onDur": 1200, "offDur": 2400},
                {"time": 7200, "mode": 0, "level": 0},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "drip")
    assert info["state"] == "cycle"
    assert info["on_minutes"] == 20
    assert info["off_minutes"] == 40
    assert sensor_module._recipe_device_label("drip", info) == "20m on / 40m off"


def test_compute_recipe_device_schedule_manual_drip_zero_is_off(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 2 * 3600)
    content = {
        "drip": {
            "slot": [
                {"time": 0, "mode": 0, "level": 0},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "drip")
    assert info["state"] == "manual"
    assert sensor_module._recipe_device_label("drip", info) == "Off"


def test_compute_recipe_device_schedule_air_conditioner(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(sensor_module, "_seconds_from_midnight", lambda: 12 * 3600)
    content = {
        "aircd": {
            "slot": [
                {"time": 0, "state": 1, "func": 1, "tTemp": 2700},
                {"time": 64800, "state": 1, "func": 1, "tTemp": 2400},
            ]
        }
    }

    info = sensor_module._compute_recipe_device_schedule(content, "aircd")
    assert info["state"] == "on"
    assert info["function"] == 1
    assert info["target_temperature"] == 27.0
    assert info["next_time"] == "18:00"
    assert sensor_module._recipe_device_label("air_conditioner", info) == "Cooling"


@pytest.mark.parametrize("model,has_water_level", [("VSHUMH05", False), ("VSHUMH05X", True), ("VSHUMH09", True)])
async def test_sensor_setup_creates_probe_sensors_for_humidifier(
    hass: HomeAssistant, model: str, has_water_level: bool,
) -> None:
    coordinator = _StubCoordinator(device_type="humidifier", client_id=f"vivosun-{model}-acc-dev-1")
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    expected = {
        f"vivosun_growhub_{_DEV_ID}_pTemp",
        f"vivosun_growhub_{_DEV_ID}_pHumi",
        f"vivosun_growhub_{_DEV_ID}_pVpd",
        f"vivosun_growhub_{_DEV_ID}_coreTemp",
    }
    if has_water_level:
        expected.add(f"vivosun_growhub_{_DEV_ID}_waterLv")
    if model == "VSHUMH05":
        expected.add(f"vivosun_growhub_{_DEV_ID}_hmdf.lv")
    assert len(added) == len(expected)
    assert {entity.unique_id for entity in added} == expected


async def test_sensor_setup_creates_probe_sensors_for_dehumidifier(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator(device_type="dehumidifier")
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert len(added) == 3
    assert {entity.unique_id for entity in added} == {
        f"vivosun_growhub_{_DEV_ID}_pTemp",
        f"vivosun_growhub_{_DEV_ID}_pHumi",
        f"vivosun_growhub_{_DEV_ID}_pVpd",
    }


async def test_sensor_water_level_scales_raw_value(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator(device_type="humidifier", client_id="vivosun-VSHUMH09-acc-dev-1")
    coordinator.data = {"sensors": {_DEV_ID: {"waterLv": 42750}}}

    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunChannelSensorEntity] = []

    def _add(entities: list[VivosunChannelSensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)
    water_level = next(e for e in added if e.unique_id.endswith("_waterLv"))
    assert water_level.native_value == 42.75
    assert water_level.native_unit_of_measurement == PERCENTAGE


async def test_vgrow_dwc_water_sensors_are_model_scoped(hass: HomeAssistant) -> None:
    async def setup(coordinator: _StubCoordinator) -> dict[str, VivosunChannelSensorEntity]:
        entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
        hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
            entry_id=entry.entry_id,
            coordinator=cast("object", coordinator),
        )
        added: list[VivosunChannelSensorEntity] = []
        await async_setup_entry(hass, entry, added.extend)
        return {entity.unique_id: entity for entity in added}

    vgrow = _StubCoordinator(client_id="vivosun-VSCTLY18-acc-dev-1")
    vgrow.data = {"sensors": {_DEV_ID: {"waterLv": 7500, "waterT": 2226}}}
    vgrow_entities = await setup(vgrow)
    level = vgrow_entities[f"vivosun_growhub_{_DEV_ID}_waterLv"]
    temperature = vgrow_entities[f"vivosun_growhub_{_DEV_ID}_waterT"]
    # Contributor's DWC kit sample: 75% level and 22.26 C.
    assert level.native_value == 75.0
    assert temperature.native_value == 22.26
    assert temperature.native_unit_of_measurement == UnitOfTemperature.CELSIUS

    other_entities = await setup(_StubCoordinator())
    assert level.unique_id not in other_entities
    assert temperature.unique_id not in other_entities

    vgrow.data = {"sensors": {_DEV_ID: {"waterLv": 0, "waterT": 0}}}
    assert level.native_value == 0
    assert temperature.native_value == 0
    vgrow.data = {"sensors": {_DEV_ID: {}}}
    assert level.native_value is None
    assert temperature.native_value is None


@pytest.mark.parametrize(("model", "has_output"), [("VSHTW72", True), ("VSHTW70", True), ("VSHTW50", False)])
async def test_heater_output_sensor_is_model_scoped(hass: HomeAssistant, model: str, has_output: bool) -> None:
    coordinator = _StubCoordinator(device_type="heater", client_id=f"vivosun-{model}-acc-dev-1")
    coordinator.data = {"sensors": {_DEV_ID: {"pTemp": 1648, "heat.lv": 20}}}
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id,
        coordinator=cast("object", coordinator),
    )
    added: list[VivosunChannelSensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    entities = {entity.unique_id: entity for entity in added}

    output = entities.get(f"vivosun_growhub_{_DEV_ID}_heat.lv")
    assert (output is not None) is has_output
    assert {f"vivosun_growhub_{_DEV_ID}_{key}" for key in ("pTemp", "pHumi", "pVpd")} <= set(entities)
    if output is None:
        return
    assert output.native_value == 20.0
    assert output.native_unit_of_measurement == PERCENTAGE
    assert output.state_class == SensorStateClass.MEASUREMENT
    coordinator.data = {"sensors": {_DEV_ID: {"heat.lv": 0}}}
    assert output.native_value == 0.0
    coordinator.data = {"sensors": {_DEV_ID: {}}}
    assert output.native_value is None
