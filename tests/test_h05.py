from __future__ import annotations

import json
from itertools import permutations
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub import humidifier, number
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.h05 import H05Reports
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


@pytest.mark.parametrize("full_off", [False, True])
def test_h05_remembers_latest_positive_level_without_reversing_off(full_off: bool) -> None:
    for order in permutations([(10, 70), (11, 85), (12, 0)]):
        reports = H05Reports()
        for version, level in order:
            state = reports.apply(version, {"manual_level": level}, full=full_off and version == 12)
        assert state == {"manual_level": 0}
        assert reports.restore_level == 85


async def test_h05_reported_controls(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = VivosunCoordinator(hass, object(), email="test", password="test")
    route = MqttRoute("synthetic-VSHUMH05-1", "prefix/h05")
    coordinator._devices = [DeviceInfo("h05", "VSHUMH05", route, "H05", True, 1, "humidifier")]
    coordinator._build_topic_maps()
    coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
    publish = coordinator.async_publish_shadow_update = AsyncMock()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    units, levels = [], []
    await humidifier.async_setup_entry(hass, entry, units.extend)
    await number.async_setup_entry(hass, entry, levels.extend)
    unit, = units
    mist, = levels

    async def report(version: int, data: dict[str, object], kind: str = "reported", topic: str = "update") -> None:
        await coordinator._handle_mqtt_publish(
            f"$aws/things/{route.thing}/shadow/{topic}/accepted",
            json.dumps({"version": version, "state": {kind: {"hmdf": data}}}).encode(), 1,
        )

    def sent(expected: dict[str, object]) -> None:
        publish.assert_awaited_once_with({"state": {"desired": {"hmdf": expected}}}, device_id="h05")
        publish.reset_mock()

    try:
        assert unit.available_modes == ["manual", "cycle", "auto"]
        await report(1, {"mode": 0, "inPlan": 0}, "desired")
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_on()
        await report(2, {"mode": 0, "inPlan": 0, "manu": {"lv": 0}})
        await unit.async_turn_on()
        sent({"mode": 0, "manu": {"lv": 35}})
        with pytest.raises(ServiceValidationError):
            await mist.async_set_native_value(101)
        await report(3, {"lv": 70, "manu": {"lv": 70}})
        assert unit.is_on and unit.mode == "manual" and mist.native_value == 70
        await mist.async_set_native_value(50)
        sent({"mode": 0, "manu": {"lv": 50}})
        await unit.async_turn_off()
        sent({"mode": 0, "manu": {"lv": 0}})
        await report(4, {"inPlan": 0, "mode": 0, "manu": {"lv": 0}, "lv": 0}, topic="get")
        assert unit.is_on is False
        await unit.async_turn_on()
        sent({"mode": 0, "manu": {"lv": 70}})
        await unit.async_set_mode("cycle")
        sent({"mode": 1})
        await report(5, {"mode": 1, "lv": 0})
        assert unit.is_on and unit.mode == "cycle" and not mist.available
        await unit.async_set_mode("auto")
        sent({"mode": 2})
        await report(6, {"mode": 2, "lv": 100, "auto": {"tHumi": 5700, "tVpd": 120, "vpdSwit": 0}})
        assert unit.is_on and unit.mode == "auto" and unit.target_humidity == 57
        assert unit.extra_state_attributes == {"level": 100, "control_basis": "humidity"}
        await unit.async_set_humidity(60)
        sent({"auto": {"tHumi": 6000}})
        await report(7, {"auto": {"vpdSwit": 1}})
        assert unit.target_humidity is None
        assert unit.extra_state_attributes == {"level": 100, "control_basis": "vpd", "target_vpd_kpa": 1.2}
        with pytest.raises(ServiceValidationError):
            await unit.async_set_humidity(60)
        with pytest.raises(ServiceValidationError):
            await mist.async_set_native_value(50)
        await report(8, {"inPlan": 1})
        await report(7, {"inPlan": 0})
        await report(9, {"inPlan": 0}, "desired")
        assert unit.is_on is None and unit.mode is None
        assert "control_basis" not in unit.extra_state_attributes
        assert "target_vpd_kpa" not in unit.extra_state_attributes
        for action in (unit.async_turn_on(), unit.async_turn_off(), unit.async_set_mode("manual"),
                       unit.async_set_humidity(60), mist.async_set_native_value(50)):
            with pytest.raises(ServiceValidationError):
                await action
        publish.assert_not_awaited()
        await report(10, {"mode": 0, "manu": {"lv": 0}}, topic="get")
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_on()
        await report(11, {"inPlan": 0})
        assert mist.available
        await coordinator._disconnect_mqtt_client()
        assert not mist.available and unit.mode is None
        with pytest.raises(ServiceValidationError, match="connected"):
            await unit.async_turn_on()
        coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
        await report(10, {"mode": 0, "inPlan": 0, "manu": {"lv": 50}})
        assert not mist.available and unit.mode is None
        await report(12, {"mode": 0, "manu": {"lv": 0}}, topic="get")
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_on()
        await report(13, {"manu": {"lv": 90}}, "desired")
        await report(14, {"mode": 0, "inPlan": 0, "manu": {"lv": 0}}, topic="get")
        assert unit.is_on is False and mist.native_value == 0
        await unit.async_turn_on()
        sent({"mode": 0, "manu": {"lv": 70}})
        await report(15, {"mode": 2, "inPlan": 0, "auto": {"tHumi": 5800}}, topic="get")
        with pytest.raises(ServiceValidationError):
            await unit.async_set_humidity(55)
        await report(16, {"mode": 2, "inPlan": 0, "auto": {"vpdSwit": 0}}, topic="get")
        assert unit.target_humidity is None
        await unit.async_set_humidity(55)
        sent({"auto": {"tHumi": 5500}})
        await report(19, {"mode": 0, "inPlan": 0, "manu": {"lv": 0}}, topic="get")
        await report(18, {"manu": {"lv": 85}})
        await report(17, {"manu": {"lv": 40}})
        assert unit.is_on is False and mist.native_value == 0
        await unit.async_turn_on()
        sent({"mode": 0, "manu": {"lv": 85}})
    finally:
        await entry._async_process_on_unload(hass)
        await coordinator.async_shutdown()


async def test_h05_orders_recipe_reports_independently(hass: HomeAssistant) -> None:
    coordinator = VivosunCoordinator(hass, object(), email="test", password="test")
    route = MqttRoute("synthetic-VSHUMH05-1", "prefix/h05")
    coordinator._devices = [DeviceInfo("h05", "VSHUMH05", route, "H05", True, 1, "humidifier")]
    coordinator._build_topic_maps()
    coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
    publish = coordinator.async_publish_shadow_update = AsyncMock()
    unit = humidifier.VivosunH05HumidifierEntity(coordinator, "h05")

    async def receive(version: int, state: dict[str, object], topic: str = "update/accepted") -> None:
        body = {"version": version, "state": state}
        await coordinator._handle_mqtt_publish(
            f"$aws/things/{route.thing}/shadow/{topic}",
            json.dumps({"current": body} if topic == "update/documents" else body).encode(), 1,
        )

    manual = {"reported": {"hmdf": {"mode": 0, "inPlan": 0, "manu": {"lv": 70}}}}
    recipe = {"reported": {"hmdf": {"inPlan": 1}}}
    try:
        await receive(10, {"desired": {"hmdf": {"mode": 0}}})
        await coordinator._disconnect_mqtt_client()
        coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
        await receive(9, manual, "get/accepted")
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_off()
        await receive(10, manual, "get/accepted")
        assert unit.is_on
        await receive(12, {"desired": {"hmdf": {"inPlan": 0}}})
        await receive(11, recipe)
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_off()
        await receive(13, manual, "update/documents")
        assert unit.is_on
        await receive(16, {"reported": {"hmdf": {"manu": {"lv": 85}}}})
        await receive(15, {"reported": {"connected": 1}})
        await receive(14, recipe)
        await receive(13, manual)
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_off()
        await receive(17, {"reported": {}}, "update/documents")
        await receive(16, manual)
        assert unit.mode is None
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_off()
        await receive(20, {"reported": {"hmdf": {"inPlan": 1}}})
        await receive(19, manual, "get/accepted")
        assert unit.mode is None
        publish.assert_not_awaited()
        await receive(21, {"reported": {"hmdf": {"inPlan": 0}}})
        await unit.async_turn_off()
        publish.assert_awaited_once_with(
            {"state": {"desired": {"hmdf": {"mode": 0, "manu": {"lv": 0}}}}}, device_id="h05",
        )
        await receive(22, {"reported": {"hmdf": {"mode": 2, "auto": {"vpdSwit": 0}}}})
        await receive(24, {"reported": {"hmdf": {"auto": {"tHumi": 5500}}}})
        await receive(23, {"reported": {"hmdf": {"auto": {"vpdSwit": 1}}}})
        assert unit.target_humidity is None
        with pytest.raises(ServiceValidationError):
            await unit.async_set_humidity(60)
        await receive(25, {"reported": {"hmdf": {"auto": {"vpdSwit": 0}}}})
        assert unit.target_humidity == 55
        await receive(26, {"reported": None}, "get/accepted")
        assert unit.mode is None
        await receive(27, recipe)
        await receive(30, {"reported": {"connected": 1}})
        await coordinator._disconnect_mqtt_client()
        coordinator._mqtt_client = MagicMock(is_connected=True, disconnect=AsyncMock())
        await receive(28, manual)
        await receive(29, manual, "update/documents")
        with pytest.raises(ServiceValidationError):
            await unit.async_turn_off()
        await receive(31, manual)
        assert unit.is_on
        publish.assert_awaited_once()
    finally:
        await coordinator.async_shutdown()
