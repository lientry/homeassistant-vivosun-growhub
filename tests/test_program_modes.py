"""GrowHub mode-only programs follow genuine reports and preserve saved settings."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.fan import VivosunCirculationFanEntity, VivosunDuctFanEntity
from custom_components.vivosun_growhub.light import VivosunLightEntity
from custom_components.vivosun_growhub.models import MqttRoute, RuntimeData
from custom_components.vivosun_growhub.select import VivosunLightModeSelect, VivosunSpectrumSelect, async_setup_entry
from tests.test_fan import _controller_device, _StubCoordinator
from tests.test_light_pending import _receive, _setup

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def test_light_mode_entity_discovery_is_exact_and_has_stable_identity(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("custom_components.vivosun_growhub.select.async_get_current_platform", MagicMock)
    devices = [
        replace(_controller_device(model), model=model)
        for model in ("VSCTL001", "VSCTLE42A", "VSCTLE42AP", "VSCTLY18", "VSCTLE42A2", "VSCTLY19")
    ]
    coordinator = _StubCoordinator(devices)
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(entry.entry_id, cast("object", coordinator))
    added: list[object] = []
    await async_setup_entry(hass, entry, added.extend)
    modes = [entity for entity in added if isinstance(entity, VivosunLightModeSelect)]
    assert [mode.unique_id for mode in modes] == [
        "vivosun_growhub_VSCTL001_light_mode",
        "vivosun_growhub_VSCTLE42A_light_mode",
        "vivosun_growhub_VSCTLE42AP_light_mode",
        "vivosun_growhub_VSCTLY18_light_mode",
    ]
    assert all(mode.options == ["Manual", "Cycle"] and mode.current_option is None for mode in modes)


@pytest.mark.parametrize("model", ["VSCTL001", "VSCTL002", "VSCTLE42A", "VSCTLE42AP", "VSCTLY18"])
async def test_light_and_circulation_modes_are_mode_only_with_reported_authority(
    hass: HomeAssistant, model: str,
) -> None:
    coordinator, mqtt, _ = _setup(hass)
    coordinator._devices = [
        replace(
            coordinator._devices[0],
            model=model,
            mqtt_route=replace(coordinator._devices[0].mqtt_route, thing=f"vivosun-{model}-test"),
        )
    ]
    coordinator._build_topic_maps()
    light = VivosunLightModeSelect(coordinator, "light-0")
    fan = VivosunCirculationFanEntity(coordinator, "light-0")
    thing = f"vivosun-{model}-test"
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 99, "state": {"desired": {
                "ctrlTyp": 2, "light": {"mode": 1}, "cFan": {"mode": 1},
            }},
        })
        assert light.current_option is None and fan.preset_mode is None
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {
                "ctrlTyp": 2,
                "light": {"mode": 0, "inPlan": 0, "lv": 0, "cycle": {"onDur": 64800}},
                "cFan": {"mode": 0, "inPlan": 0, "lv": 200, "cycle": {"onDur": 3000}},
            }},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1000}},
                                      "cFan": {"mode": {"timestamp": 1000}}}},
        })
        assert light.current_option == "Manual"
        assert fan.preset_modes == ["manual", "cycle", "natural_wind"]
        assert fan.preset_mode == "natural_wind"

        await light.async_select_option("Cycle")
        await fan.async_turn_on(preset_mode="cycle")
        assert [payload["state"]["desired"] for _, payload in mqtt.published] == [
            {"light": {"mode": 1}}, {"cFan": {"mode": 1}},
        ]
        assert ("light-0", "light", "mode") in coordinator._pending_fields
        assert ("light-0", "cFan", "mode") in coordinator._pending_fields
        assert light.current_option == "Manual"
        assert fan.preset_mode == "natural_wind"

        for channel, token in (("light", mqtt.published[0][1]["clientToken"]),
                               ("cFan", mqtt.published[1][1]["clientToken"])):
            await _receive(coordinator, thing, "update/accepted", {
                "clientToken": token, "version": 101,
                "state": {"desired": {channel: {"mode": 1}}},
            })
        assert light.current_option == "Manual" and fan.preset_mode == "natural_wind"
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"light": {"mode": 1}, "cFan": {"mode": 1}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 999}},
                                      "cFan": {"mode": {"timestamp": 999}}}},
        })
        assert light.current_option == "Manual" and fan.preset_mode == "natural_wind"
        assert ("light-0", "light", "mode") in coordinator._pending_fields
        assert ("light-0", "cFan", "mode") in coordinator._pending_fields
        await _receive(coordinator, thing, "update/accepted", {
            "version": 102, "state": {"reported": {"light": {"mode": 1}, "cFan": {"mode": 1}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1010}},
                                      "cFan": {"mode": {"timestamp": 1010}}}},
        })
        assert light.current_option == "Cycle" and fan.preset_mode == "cycle"
        assert VivosunLightEntity(coordinator, "light-0").extra_state_attributes["operation_mode"] == "cycle"
        assert fan.extra_state_attributes["operation_mode"] == "cycle"
        assert not [key for key in coordinator._pending_fields if key[-1] == "mode"]

        await light.async_select_option("Manual")
        await fan.async_set_preset_mode("manual")
        assert [payload["state"]["desired"] for _, payload in mqtt.published[2:]] == [
            {"light": {"mode": 0}}, {"cFan": {"mode": 0}},
        ]
        assert light.current_option == "Cycle" and fan.preset_mode == "cycle"
        await _receive(coordinator, thing, "update/accepted", {
            "version": 103, "state": {"reported": {"light": {"mode": 0}, "cFan": {"mode": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1020}},
                                      "cFan": {"mode": {"timestamp": 1020}}}},
        })
        assert light.current_option == "Manual" and fan.preset_mode == "natural_wind"
        assert fan.extra_state_attributes["cycle_settings"]["on_minutes"] == 50
        assert len(mqtt.published) == 4
        await fan.async_turn_off()
        await fan.async_set_preset_mode("natural_wind")
        assert [payload["state"]["desired"] for _, payload in mqtt.published[4:]] == [
            {"cFan": {"mode": 0, "manu": {"lv": 0}}},
            {"cFan": {"mode": 0, "manu": {"lv": 200}}},
        ]
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("channel", "selection", "level"), [("cFan", 2, 44), ("dFan", 5, 30)])
async def test_manual_turn_on_starts_stopped_e25_fan(
    hass: HomeAssistant, channel: str, selection: int, level: int,
) -> None:
    coordinator, mqtt, _ = _setup(hass)
    thing = "vivosun-VSCTL002-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTL002", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    fan = (VivosunCirculationFanEntity(coordinator, "light-0") if channel == "cFan"
           else VivosunDuctFanEntity(coordinator, "light-0"))
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"ctrlTyp": selection, channel: {"mode": 1, "lv": 0}}},
        })
        assert not fan.is_on
        await fan.async_turn_on(preset_mode="manual")
        assert [payload["state"] for _, payload in mqtt.published] == [
            {"desired": {channel: {"mode": 0, "manu": {"lv": level}}}},
        ]
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("model", "auto_code", "cycle_code"), [
    ("VSCTL001", 1, None), ("VSCTL002", 2, 1), ("VSCTLE42A", 2, 1), ("VSCTLE42AP", 2, 1),
    ("VSCTLY18", 2, 1),
])
async def test_duct_presets_write_and_confirm_distinct_modes(
    hass: HomeAssistant, model: str, auto_code: int, cycle_code: int | None,
) -> None:
    coordinator, mqtt, _ = _setup(hass)
    thing = f"vivosun-{model}-test"
    coordinator._devices = [
        replace(coordinator._devices[0], model=model,
                mqtt_route=replace(coordinator._devices[0].mqtt_route, thing=thing)),
    ]
    coordinator._build_topic_maps()
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    key = ("light-0", "dFan", "mode")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"ctrlTyp": 5, "dFan": {"mode": 0, "lv": 0}}},
            "metadata": {"reported": {"dFan": {"mode": {"timestamp": 1000}}}},
        })
        assert duct.preset_mode == "manual"
        if cycle_code is not None:
            assert duct.preset_modes == ["manual", "auto", "cycle"]
        else:
            assert duct.preset_modes == ["manual", "auto"]
            with pytest.raises(ValueError):
                await duct.async_set_preset_mode("cycle")
            assert not mqtt.published
        sequence = [("auto", auto_code), ("manual", 0)]
        if cycle_code is not None:
            sequence.insert(1, ("cycle", cycle_code))
        previous = 0
        previous_preset = "manual"
        for index, (preset, code) in enumerate(sequence):
            version = 101 + index * 2
            if preset == "auto":
                await duct.async_turn_on(preset_mode=preset)
            else:
                await duct.async_set_preset_mode(preset)
            payload = mqtt.published[-1][1]
            assert payload["state"] == {"desired": {"dFan": {"mode": code}}}
            assert key in coordinator._pending_fields
            assert duct.extra_state_attributes["operation_mode"] == previous_preset
            await _receive(coordinator, thing, "update/accepted", {
                "version": version, "clientToken": payload["clientToken"], "state": payload["state"],
            })
            assert key in coordinator._pending_fields
            assert coordinator.reported_operation_mode("light-0", "dFan") == previous
            assert duct.extra_state_attributes["operation_mode"] == previous_preset
            await _receive(coordinator, thing, "update/accepted", {
                "version": version + 1, "state": {"reported": {"dFan": {"mode": code}}},
                "metadata": {"reported": {"dFan": {"mode": {"timestamp": 1010 + index}}}},
            })
            assert key not in coordinator._pending_fields
            assert coordinator.reported_operation_mode("light-0", "dFan") == code
            assert duct.preset_mode == preset
            assert duct.extra_state_attributes["operation_mode"] == preset
            previous = code
            previous_preset = preset
        if model == "VSCTL002":
            await _receive(coordinator, thing, "update/accepted", {
                "version": 107, "state": {"reported": {"ctrlTyp": 4}},
            })
            published = len(mqtt.published)
            with pytest.raises(ServiceValidationError, match="dFan is not selected"):
                await duct.async_set_preset_mode("cycle")
            assert len(mqtt.published) == published
            await _receive(coordinator, thing, "update/accepted", {
                "version": 108, "state": {"reported": {"ctrlTyp": 5}},
            })
        await duct.async_turn_off()
        assert mqtt.published[-1][1]["state"] == {"desired": {"dFan": {"mode": 0, "manu": {"lv": 0}}}}
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("model", ["VSCTLY19", "VSCTLE42AP2", "VSCTLX43"])
async def test_unknown_controller_has_no_duct_presets_but_retains_output_control(
    hass: HomeAssistant, model: str,
) -> None:
    coordinator, mqtt, _ = _setup(hass, model=model)
    duct = VivosunDuctFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, "thing-0", "get/accepted", {
            "version": 100, "state": {"reported": {"dFan": {"mode": 1, "lv": 50}}},
        })
        assert duct.preset_modes == [] and duct.preset_mode is None
        assert duct.percentage == 40
        with pytest.raises(ValueError):
            await duct.async_set_preset_mode("auto")
        with pytest.raises(ValueError):
            await duct.async_set_preset_mode("cycle")
        assert not mqtt.published
        await duct.async_set_percentage(40)
        assert mqtt.published[-1][1]["state"] == {"desired": {"dFan": {"mode": 0, "manu": {"lv": 50}}}}
    finally:
        await coordinator.async_shutdown()


async def test_mode_latest_intent_rejection_timeout_and_unsupported_models(hass: HomeAssistant) -> None:
    coordinator, mqtt, _ = _setup(hass)
    coordinator._devices = [
        replace(
            coordinator._devices[0],
            model="VSCTLE42A",
            mqtt_route=replace(coordinator._devices[0].mqtt_route, thing="vivosun-VSCTLE42A-test"),
        )
    ]
    coordinator._build_topic_maps()
    light = VivosunLightModeSelect(coordinator, "light-0")
    fan = VivosunCirculationFanEntity(coordinator, "light-0")
    thing = "vivosun-VSCTLE42A-test"
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"light": {"mode": 0}, "cFan": {"mode": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1000}},
                                      "cFan": {"mode": {"timestamp": 1000}}}},
        })
        await light.async_select_option("Cycle")
        first = mqtt.published[-1][1]["clientToken"]
        await light.async_select_option("Manual")
        second = mqtt.published[-1][1]["clientToken"]
        assert first != second
        await _receive(coordinator, thing, "update/rejected", {"clientToken": first, "code": 403})
        key = ("light-0", "light", "mode")
        assert coordinator._pending_fields[key].token == second
        await _receive(coordinator, thing, "update/rejected", {"clientToken": second, "code": 403})
        assert key not in coordinator._pending_fields and light.current_option == "Manual"
        with pytest.raises(ServiceValidationError):
            await light.async_select_option("Auto")

        await light.async_select_option("Cycle")
        await light.async_select_option("Manual")
        newest = coordinator._pending_fields[key].token
        await _receive(coordinator, thing, "update/accepted", {
            "version": 101, "state": {"reported": {"light": {"mode": 1}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1010}}}},
        })
        # The old genuine state may be visible, but cannot retire newer Manual intent.
        assert light.current_option == "Cycle" and coordinator._pending_fields[key].token == newest
        await _receive(coordinator, thing, "update/accepted", {
            "version": 102, "state": {"reported": {"light": {"mode": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1020}}}},
        })
        assert light.current_option == "Manual" and key not in coordinator._pending_fields

        await fan.async_set_preset_mode("cycle")
        key = ("light-0", "cFan", "mode")
        pending = coordinator._pending_fields[key]
        coordinator._expire_pending_field(key, pending.generation - 1)
        assert key in coordinator._pending_fields
        coordinator._expire_pending_field(key, pending.generation)
        assert key not in coordinator._pending_fields and fan.preset_mode == "manual"
    finally:
        await coordinator.async_shutdown()

    legacy = _StubCoordinator([replace(_controller_device("legacy"),
                                       model='VSCTLY19')])
    with pytest.raises(ServiceValidationError):
        await VivosunLightModeSelect(cast("object", legacy), "legacy").async_select_option("Cycle")
    with pytest.raises(ValueError):
        await VivosunCirculationFanEntity(cast("object", legacy), "legacy").async_set_preset_mode("cycle")
    legacy.async_publish_shadow_update.assert_not_awaited()


async def test_raw_light_mode_does_not_track_untokened_level(hass: HomeAssistant) -> None:
    coordinator, mqtt, _ = _setup(hass)
    coordinator._devices = [
        replace(
            coordinator._devices[0],
            model="VSCTLE42A",
            mqtt_route=replace(coordinator._devices[0].mqtt_route, thing="vivosun-VSCTLE42A-test"),
        )
    ]
    coordinator._build_topic_maps()
    try:
        await coordinator.async_publish_shadow_update(
            {"state": {"desired": {"light": {"mode": 1, "manu": {"lv": 25}}}}}, device_id="light-0",
        )
        assert mqtt.published[-1][1]["state"] == {"desired": {"light": {"mode": 1, "manu": {"lv": 25}}}}
        assert ("light-0", "light", "mode") in coordinator._pending_fields
        assert ("light-0", "light", "level") not in coordinator._pending_fields
    finally:
        await coordinator.async_shutdown()


async def test_mode_confirmation_is_independent_of_newer_light_output(hass: HomeAssistant) -> None:
    coordinator, mqtt, _ = _setup(hass)
    coordinator._devices = [
        replace(
            coordinator._devices[0],
            model="VSCTLE42A",
            mqtt_route=replace(coordinator._devices[0].mqtt_route, thing="vivosun-VSCTLE42A-test"),
        )
    ]
    coordinator._build_topic_maps()
    thing = "vivosun-VSCTLE42A-test"
    mode = VivosunLightModeSelect(coordinator, "light-0")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 98, "state": {"reported": {"light": {"mode": 0, "lv": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 980}, "lv": {"timestamp": 980}}}},
        })
        await mode.async_select_option("Cycle")
        await _receive(coordinator, thing, "update/accepted", {
            "version": 99, "clientToken": mqtt.published[-1][1]["clientToken"],
            "state": {"desired": {"light": {"mode": 1}}},
        })
        await _receive(coordinator, thing, "update/accepted", {
            "version": 102, "state": {"reported": {"light": {"lv": 50}}},
            "metadata": {"reported": {"light": {"lv": {"timestamp": 1020}}}},
        })
        await _receive(coordinator, thing, "update/accepted", {
            "version": 101, "state": {"reported": {"light": {"mode": 1, "lv": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1010}, "lv": {"timestamp": 1000}}}},
        })
        assert mode.current_option == "Cycle"
        assert ("light-0", "light", "mode") not in coordinator._pending_fields
        assert VivosunLightEntity(coordinator, "light-0").brightness == 128
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("model", ["VSCTLE42A", "VSCTL002"])
async def test_older_get_does_not_authorize_manual_while_mode_is_pending(hass: HomeAssistant, model: str) -> None:
    coordinator, mqtt, _ = _setup(hass)
    thing = f"vivosun-{model}-test"
    coordinator._devices = [replace(coordinator._devices[0], model=model, mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    fan = VivosunCirculationFanEntity(coordinator, "light-0")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"ctrlTyp": 4, "cFan": {"mode": 1, "inPlan": 0}}},
            "metadata": {"reported": {"cFan": {"mode": {"timestamp": 1000}}}},
        })
        await fan.async_set_preset_mode("manual")
        token = mqtt.published[-1][1]["clientToken"]
        await _receive(coordinator, thing, "update/accepted", {
            "version": 102, "clientToken": token, "state": {"desired": {"cFan": {"mode": 0}}},
        })
        await _receive(coordinator, thing, "get/accepted", {
            "version": 101, "state": {"reported": {"cFan": {"mode": 0}}},
            "metadata": {"reported": {"cFan": {"mode": {"timestamp": 1010}}}},
        })
        assert not coordinator.manual_restore_allowed("light-0", "cFan")
        assert ("light-0", "cFan", "mode") in coordinator._pending_fields

        await _receive(coordinator, thing, "update/rejected", {"clientToken": token, "code": 403})
        assert fan.preset_mode == "cycle"
        assert not coordinator.manual_restore_allowed("light-0", "cFan")
    finally:
        await coordinator.async_shutdown()


async def test_mode_report_without_timestamp_preserves_leaf_order(hass: HomeAssistant) -> None:
    coordinator, _, _ = _setup(hass)
    thing = "vivosun-VSCTLE42A-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTLE42A", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    mode = VivosunLightModeSelect(coordinator, "light-0")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"light": {"mode": 0, "inPlan": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1000}}}},
        })
        await _receive(coordinator, thing, "update/accepted", {
            "version": 101, "state": {"reported": {"light": {"mode": 1}}},
        })
        assert mode.current_option == "Cycle"
        await _receive(coordinator, thing, "get/accepted", {
            "version": 102, "state": {"reported": {"light": {"mode": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 900}}}},
        })
        assert mode.current_option == "Cycle"
        assert not coordinator.manual_restore_allowed("light-0", "light")

        await _receive(coordinator, thing, "update/accepted", {
            "version": 103, "state": {"reported": {"light": {"mode": 0}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1030}}}},
        })
        assert mode.current_option == "Manual"
        assert coordinator.manual_restore_allowed("light-0", "light")
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("channel", "selection", "away", "back", "mode", "pending"), [
    ("cFan", 2, 5, 4, 1, None),
    ("dFan", 5, 2, 5, 0, 1),
    ("light", 2, 5, 2, 1, 0),
])
async def test_e25_remap_retires_mode_and_pending_command(
    hass: HomeAssistant, channel: str, selection: int, away: int, back: int, mode: int, pending: int | None,
) -> None:
    coordinator, mqtt, _ = _setup(hass)
    thing = "vivosun-VSCTL002-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTL002", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()

    async def report(version: int, reported: dict[str, object], topic: str = "update/accepted") -> None:
        await _receive(coordinator, thing, topic, {"version": version, "state": {"reported": reported}})

    try:
        facts = {channel: {"mode": mode, "inPlan": 0}}
        await report(100, {"ctrlTyp": selection, **facts}, "get/accepted")
        assert coordinator.reported_operation_mode("light-0", channel) == mode
        if channel == "cFan":
            await report(101, {"ctrlTyp": 4})
            assert VivosunCirculationFanEntity(coordinator, "light-0").preset_mode == "cycle"
        if pending is not None:
            await coordinator.async_publish_shadow_update({"state": {"desired": {channel: {"mode": pending}}}})
            token = mqtt.published[-1][1]["clientToken"]
            await _receive(coordinator, thing, "update/accepted", {
                "version": 102, "clientToken": token,
                "state": {"desired": {channel: {"mode": pending}}},
            })
        await report(103, {"ctrlTyp": away})
        await report(104, {"ctrlTyp": back})
        await report(103, facts, "get/accepted")
        assert coordinator.reported_operation_mode("light-0", channel) is None
        if channel == "dFan":
            assert VivosunDuctFanEntity(coordinator, "light-0").preset_mode is None
        elif channel == "cFan":
            assert VivosunCirculationFanEntity(coordinator, "light-0").preset_mode is None
        await report(104, facts, "get/accepted")
        assert coordinator.reported_operation_mode("light-0", channel) == mode
        assert ("light-0", channel, "mode") not in coordinator._pending_fields
    finally:
        await coordinator.async_shutdown()


async def test_e25_first_discovery_accepts_saved_program_with_older_leaf_timestamps(hass: HomeAssistant) -> None:
    coordinator, mqtt, _ = _setup(hass)
    publish = mqtt.publish = AsyncMock()
    thing = "vivosun-VSCTL002-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTL002", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    mode = VivosunLightModeSelect(coordinator, "light-0")
    spectrum = VivosunSpectrumSelect(coordinator, "light-0")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100,
            "state": {"reported": {"ctrlTyp": 2, "light": {"mode": 1, "inPlan": 0}}},
            "metadata": {"reported": {
                "ctrlTyp": {"timestamp": 1000}, "light": {"mode": {"timestamp": 900}, "inPlan": {"timestamp": 910}},
            }},
        })
        assert mode.current_option == "Cycle"
        await spectrum.async_select_option("Bloom")
        assert json.loads(publish.await_args.args[1])["state"] == {"desired": {"light": {"cycle": {"spec": 100}}}}
    finally:
        await coordinator.async_shutdown()


async def test_e25_reselected_light_recovers_unchanged_output_from_current_get(hass: HomeAssistant) -> None:
    coordinator, _, lights = _setup(hass)
    thing = "vivosun-VSCTL002-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTL002", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    light = lights[0]

    async def read(version: int, reported: dict[str, object], stamps: dict[str, object]) -> None:
        await _receive(coordinator, thing, "get/accepted", {
            "version": version, "state": {"reported": reported}, "metadata": {"reported": stamps},
        })

    try:
        latest_level = {"light": {"lv": {"timestamp": 1000}}}
        await read(100, {"ctrlTyp": 2, "light": {"lv": 50}}, latest_level)
        assert light.brightness == 128
        await read(103, {"ctrlTyp": 5}, {})
        await read(104, {"ctrlTyp": 2}, {})
        await read(102, {"light": {"lv": 50}}, latest_level)
        assert light.brightness is None
        await read(104, {"light": {"lv": 70}}, {"light": {"lv": {"timestamp": 990}}})
        assert light.brightness is None
        await read(105, {"light": {"lv": 50}}, latest_level)
        assert light.brightness == 128
        await read(106, {"light": {"lv": 70}}, latest_level)
        assert light.brightness == 128
    finally:
        await coordinator.async_shutdown()


async def test_e25_timestampless_get_keeps_remap_floor_for_spectrum(hass: HomeAssistant) -> None:
    coordinator, mqtt, _ = _setup(hass)
    publish = mqtt.publish = AsyncMock()
    thing = "vivosun-VSCTL002-test"
    coordinator._devices = [replace(coordinator._devices[0], model="VSCTL002", mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    spectrum = VivosunSpectrumSelect(coordinator, "light-0")

    async def read(version: int, reported: dict[str, object], stamps: dict[str, object]) -> None:
        await _receive(coordinator, thing, "get/accepted", {
            "version": version, "state": {"reported": reported}, "metadata": {"reported": stamps},
        })

    try:
        cycle = {"mode": 1, "inPlan": 0}
        await read(100, {"ctrlTyp": 2, "light": cycle}, {"light": {"mode": {"timestamp": 1000}}})
        await read(103, {"ctrlTyp": 5}, {"ctrlTyp": {"timestamp": 1030}})
        await read(104, {"ctrlTyp": 2}, {"ctrlTyp": {"timestamp": 1040}})
        await read(104, {"light": cycle}, {})
        assert coordinator.reported_operation_mode("light-0", "light") == 1

        manual = {"light": {"mode": 0, "inPlan": 0}}
        await read(105, manual, {"light": {"mode": {"timestamp": 1035}}})
        assert not coordinator.manual_restore_allowed("light-0", "light")
        await spectrum.async_select_option("Bloom")
        assert json.loads(publish.await_args.args[1])["state"] == {"desired": {"light": {"cycle": {"spec": 100}}}}

        await read(106, manual, {"light": {"mode": {"timestamp": 1050}}})
        await spectrum.async_select_option("Bloom")
        assert json.loads(publish.await_args.args[1])["state"] == {"desired": {"light": {"manu": {"spec": 100}}}}
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(("read_version", "ack_has_timestamp"), [(101, True), (103, True), (103, False)])
@pytest.mark.parametrize(("model", "initial", "requested"), [("VSCTLE42A", 1, 0), ("VSCTL002", 0, 1)])
async def test_spectrum_write_requires_accepted_manual_report(
    hass: HomeAssistant, read_version: int, ack_has_timestamp: bool, model: str, initial: int, requested: int,
) -> None:
    coordinator, mqtt, _ = _setup(hass)
    thing = f"vivosun-{model}-test"
    coordinator._devices = [replace(coordinator._devices[0], model=model, mqtt_route=MqttRoute(thing, "topic/0"))]
    coordinator._build_topic_maps()
    publish = mqtt.publish = AsyncMock()
    mode = VivosunLightModeSelect(coordinator, "light-0")
    spectrum = VivosunSpectrumSelect(coordinator, "light-0")
    try:
        await _receive(coordinator, thing, "get/accepted", {
            "version": 100, "state": {"reported": {"ctrlTyp": 2, "light": {"mode": initial, "inPlan": 0, "spec": 50}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1000}}}},
        })
        await mode.async_select_option(("Manual", "Cycle")[requested])
        token = json.loads(publish.await_args.args[1])["clientToken"]
        desired_metadata = {"light": {"mode": {"timestamp": 1020}}} if ack_has_timestamp else {}
        await _receive(coordinator, thing, "update/accepted", {
            "version": 102, "clientToken": token, "state": {"desired": {"light": {"mode": requested}}},
            "metadata": {"desired": desired_metadata},
        })
        await _receive(coordinator, thing, "get/accepted", {
            "version": read_version, "state": {"reported": {"light": {"mode": requested, "spec": 20}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1010}}}},
        })
        assert spectrum.current_option == "Seedling"
        if initial == 1:
            with pytest.raises(ServiceValidationError, match="manual mode"):
                await spectrum.async_select_option("Bloom")
        assert mode.current_option == ("Manual", "Cycle")[initial]
        assert ("light-0", "light", "mode") in coordinator._pending_fields
        assert publish.await_count == 1

        await _receive(coordinator, thing, "update/accepted", {
            "version": 104, "state": {"reported": {"light": {"mode": requested}}},
            "metadata": {"reported": {"light": {"mode": {"timestamp": 1040}}}},
        })
        assert mode.current_option == ("Manual", "Cycle")[requested]
        assert ("light-0", "light", "mode") not in coordinator._pending_fields
        await spectrum.async_select_option("Bloom")
        assert publish.await_count == 2
        assert publish.await_args.kwargs == {"qos": 1}
        path = "cycle" if requested else "manu"
        assert json.loads(publish.await_args.args[1])["state"] == {"desired": {"light": {path: {"spec": 100}}}}
    finally:
        await coordinator.async_shutdown()
