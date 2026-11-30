from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.fan import VivosunCirculationFanEntity, VivosunDuctFanEntity
from custom_components.vivosun_growhub.models import RuntimeData
from custom_components.vivosun_growhub.select import VivosunLightModeSelect
from custom_components.vivosun_growhub.select import async_setup_entry as setup_select
from custom_components.vivosun_growhub.switch import VivosunX42AISwitch
from custom_components.vivosun_growhub.switch import async_setup_entry as setup_switch
from tests.test_light_pending import _LocalMqtt, _receive, _setup

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_x42_discovery_and_presets_remain_visible_with_ai(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator, mqtt, (light,) = _setup(hass, model="VSCTLX42")
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, coordinator)
    monkeypatch.setattr("custom_components.vivosun_growhub.select.async_get_current_platform", MagicMock)
    added: list[object] = []
    try:
        await setup_switch(hass, entry, added.extend)
        await setup_select(hass, entry, added.extend)
        ai, = [entity for entity in added if isinstance(entity, VivosunX42AISwitch)]
        mode, = [entity for entity in added if isinstance(entity, VivosunLightModeSelect)]
        cfan = VivosunCirculationFanEntity(coordinator, "light-0")
        duct = VivosunDuctFanEntity(coordinator, "light-0")
        assert ai.unique_id == "vivosun_growhub_light-0_ai_control"
        assert ai.is_on is None
        assert mode.options == ["Manual", "Cycle"]
        assert cfan.preset_modes == ["manual", "cycle", "natural_wind"]
        assert duct.preset_modes == ["manual", "auto", "cycle"]
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {
                "aiMode": 1, "light": {"mode": 0, "lv": 50},
                "cFan": {"mode": 0, "lv": 70}, "dFan": {"mode": 0, "lv": 30},
            }},
        })
        assert ai.is_on is True
        assert light.available and cfan.available and duct.available and mode.available
        assert light.brightness == 128 and cfan.percentage == 50 and duct.percentage == 10
        assert mode.current_option is None and cfan.preset_mode is None and duct.preset_mode is None
        for action in (mode.async_select_option("Cycle"), cfan.async_set_preset_mode("cycle"),
                       duct.async_set_preset_mode("auto"), duct.async_turn_on(preset_mode="manual", percentage=40)):
            with pytest.raises(ServiceValidationError, match="Turn off AI mode"):
                await action
        assert not mqtt.published
        await duct.async_turn_on(preset_mode="manual")
        await duct.async_set_percentage(40)
        await light.async_turn_off()
        assert [payload["state"] for _, payload in mqtt.published] == [
            {"desired": {"dFan": {"mode": 0, "manu": {"lv": 30}}}},
            {"desired": {"dFan": {"mode": 0, "manu": {"lv": 50}}}},
            {"desired": {"light": {"mode": 0, "manu": {"lv": 0}}}},
        ]
    finally:
        await coordinator.async_shutdown()


async def test_x42_reported_modes_and_literal_writes(hass: HomeAssistant) -> None:
    coordinator, mqtt, (light,) = _setup(hass, model="VSCTLX42")
    ai = VivosunX42AISwitch(coordinator, "light-0")
    mode = VivosunLightModeSelect(coordinator, "light-0")
    cfan = VivosunCirculationFanEntity(coordinator, "light-0")
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {
                "aiMode": 0, "light": {"mode": 0, "lv": 30},
                "cFan": {"mode": 0, "lv": 70}, "dFan": {"mode": 0, "lv": 30},
            }},
        })
        assert ai.is_on is False
        assert mode.current_option == "Manual" and cfan.preset_mode == duct.preset_mode == "manual"
        await mode.async_select_option("Cycle")
        await cfan.async_set_preset_mode("cycle")
        await duct.async_set_preset_mode("cycle")
        assert [payload["state"] for _, payload in mqtt.published] == [
            {"desired": {"light": {"mode": 1}}},
            {"desired": {"cFan": {"mode": 1}}},
            {"desired": {"dFan": {"mode": 1}}},
        ]
        assert mode.current_option == "Manual" and cfan.preset_mode == duct.preset_mode == "manual"
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 101, "state": {"desired": {"aiMode": 1, "dFan": {"mode": 1}}},
        })
        assert ai.is_on is False and duct.preset_mode == "manual"
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 102, "state": {"reported": {
                "light": {"mode": 1}, "cFan": {"mode": 1}, "dFan": {"mode": 1},
            }},
        })
        assert mode.current_option == "Cycle" and cfan.preset_mode == duct.preset_mode == "cycle"
        assert light.brightness == 76 and duct.percentage == 10
        await duct.async_set_preset_mode("auto")
        assert mqtt.published[-1][1]["state"] == {"desired": {"dFan": {"mode": 2}}}
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 103, "state": {"reported": {"dFan": {"mode": 2}}},
        })
        assert duct.preset_mode == "auto"
        await duct.async_set_preset_mode("manual")
        assert mqtt.published[-1][1]["state"] == {"desired": {"dFan": {"mode": 0}}}
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("invalid", [None, False, True, "0", -1, 2])
async def test_x42_invalid_ai_state_is_unknown_not_off(hass: HomeAssistant, invalid: object) -> None:
    coordinator, mqtt, _ = _setup(hass, model="VSCTLX42")
    ai = VivosunX42AISwitch(coordinator, "light-0")
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"desired": {"aiMode": 0}},
        })
        assert ai.is_on is None
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 101, "state": {"reported": {"aiMode": 0, "dFan": {"mode": 0}}},
        })
        assert ai.is_on is False
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 102, "state": {"reported": {"aiMode": invalid}},
        })
        assert ai.is_on is None and duct.preset_mode is None
        with pytest.raises(ServiceValidationError, match="AI mode must be confirmed off"):
            await duct.async_set_preset_mode("auto")
        assert not mqtt.published
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 101, "state": {"reported": {"aiMode": 0}},
        })
        assert ai.is_on is None
    finally:
        await coordinator.async_shutdown()


async def test_x42_ai_state_recovery_requires_current_report(hass: HomeAssistant) -> None:
    coordinator, _, _ = _setup(hass, model="VSCTLX42")
    ai = VivosunX42AISwitch(coordinator, "light-0")
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {"aiMode": 0, "dFan": {"mode": 0, "lv": 30}}},
        })
        assert ai.is_on is False and duct.preset_mode == "manual"
        await coordinator._disconnect_mqtt_client()
        assert ai.is_on is None and duct.preset_mode is None
        mqtt = _LocalMqtt()
        coordinator._mqtt_client = cast("object", mqtt)
        await coordinator._async_request_shadow_refresh("light-0")
        token = mqtt.published[-1][1]["clientToken"]
        for suffix, document in (
            ("get/accepted", {"version": 100, "state": {"reported": {"aiMode": 0}}}),
            ("update/documents", {
                "previous": {"version": 100, "state": {"reported": {"aiMode": 0}}},
                "current": {"version": 101, "state": {"reported": {"aiMode": 0}}},
            }),
        ):
            await _receive(coordinator, "thing-0", suffix, document)
            assert ai.is_on is None
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 102, "clientToken": token, "state": {"reported": {"aiMode": 1}},
        })
        assert ai.is_on is True and duct.preset_mode is None
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 103, "state": {"reported": {"aiMode": 0, "dFan": {"mode": 2}}},
        })
        assert ai.is_on is False and duct.preset_mode == "auto"
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 104, "state": {"reported": {"connected": 0}},
        })
        assert ai.is_on is None
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("newer_snapshot", [False, True])
async def test_x42_ai_transition_ordered_by_leaf_evidence(hass: HomeAssistant, newer_snapshot: bool) -> None:
    coordinator, mqtt, _ = _setup(hass, model="VSCTLX42")
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {"aiMode": 0, "dFan": {"mode": 0}}},
        })
        if newer_snapshot:
            await _receive(coordinator, "thing-0", "update/documents", {
                "previous": {"version": 101, "state": {"reported": {"aiMode": 0}}},
                "current": {"version": 102, "state": {"reported": {"aiMode": 0}}},
            })
        else:
            await _receive(coordinator, "thing-0", "update/accepted", {
                "version": 102, "state": {"reported": {"algo": {"target": {"policy": 1}}}},
            })
        await _receive(coordinator, "thing-0", "update/accepted", {
            "version": 101, "state": {"reported": {"aiMode": 1}},
        })
        assert coordinator.x42_ai_active("light-0") is not newer_snapshot
        if not newer_snapshot:
            with pytest.raises(ServiceValidationError, match="Turn off AI mode"):
                await duct.async_set_preset_mode("auto")
            assert not mqtt.published
    finally:
        await coordinator.async_shutdown()
