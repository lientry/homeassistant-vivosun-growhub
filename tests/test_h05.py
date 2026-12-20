from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub import humidifier, number
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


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
        await report(6, {"mode": 2, "auto": {"tHumi": 5800, "vpdSwit": 0}})
        assert unit.is_on and unit.mode == "auto" and unit.target_humidity == 58
        await unit.async_set_humidity(60)
        sent({"auto": {"tHumi": 6000}})
        await report(7, {"auto": {"vpdSwit": 1}})
        assert unit.target_humidity is None
        with pytest.raises(ServiceValidationError):
            await unit.async_set_humidity(60)
        with pytest.raises(ServiceValidationError):
            await mist.async_set_native_value(50)
        await report(8, {"inPlan": 1})
        await report(7, {"inPlan": 0})
        await report(9, {"inPlan": 0}, "desired")
        assert unit.is_on is None and unit.mode is None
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
    finally:
        await entry._async_process_on_unload(hass)
        await coordinator.async_shutdown()
