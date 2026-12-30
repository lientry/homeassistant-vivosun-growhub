from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.vivosun_growhub.devices import infer_device_type
from custom_components.vivosun_growhub.humidifier import VivosunDehumidifierEntity, VivosunH09HumidifierEntity
from custom_components.vivosun_growhub.switch import VivosunPortSwitch
from tests.test_light_pending import _receive, _setup

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator


def _device(hass: HomeAssistant, model: str) -> VivosunCoordinator:
    coordinator, _, _ = _setup(hass, model=model)
    device = coordinator._devices[0]
    coordinator._devices = [replace(device, device_type=infer_device_type("", model))]
    return coordinator


async def _report(
    coordinator: VivosunCoordinator, version: int, values: dict[str, object], *,
    kind: str = "update/accepted", meta: dict[str, object] | None = None,
) -> None:
    body = {"version": version, "state": {"reported": values}, "metadata": {"reported": meta or {}}}
    await _receive(coordinator, "thing-0", kind, {"current": body} if kind == "update/documents" else body)


@pytest.mark.parametrize("kind", ["get/accepted", "update/documents"])
async def test_cooling_orders_each_leaf(hass: HomeAssistant, kind: str) -> None:
    c = _device(hass, "VSACA08")
    await _report(c, 4, {"aircd": {"tTemp": 2100}}, meta={"aircd": {"tTemp": {"timestamp": 100}}})
    await _report(c, 1, {"aircd": {"tTemp": 2400, "func": 1}}, kind=kind)
    assert c.data["shadows"]["light-0"]["aircd"] == {"target_temp": 2100, "func": 1}
    await _report(c, 5, {"aircd": {"tTemp": 2200}})
    await _report(c, 6, {"aircd": {"tTemp": 2500}}, meta={"aircd": {"tTemp": {"timestamp": 99}}})
    assert c.data["shadows"]["light-0"]["aircd"]["target_temp"] == 2200


async def test_higher_version_can_clear_in_same_metadata_second(hass: HomeAssistant) -> None:
    c = _device(hass, "VSACA08")
    meta = {"aircd": {"tTemp": {"timestamp": 100}}}
    await _report(c, 1, {"aircd": {"tTemp": 2400}}, meta=meta)
    await _report(c, 2, {"aircd": {"tTemp": None}}, kind="get/accepted", meta=meta)
    await _report(c, 1, {"aircd": {"tTemp": 2300}}, meta=meta)
    assert c.data["shadows"]["light-0"]["aircd"].get("target_temp") is None


@pytest.mark.parametrize(("model", "channel", "key", "field"), [
    ("VSHUMH09", "hmdf", "lv", "level"), ("VSCTLE42A", "light", "spec", "spectrum"),
])
async def test_explicit_clear_uses_root_timestamp(
    hass: HomeAssistant, model: str, channel: str, key: str, field: str,
) -> None:
    c = _device(hass, model)
    await _report(c, 4, {channel: {key: 50}}, meta={channel: {key: {"timestamp": 100}}})
    await _report(c, 5, {channel: {key: None}}, meta={channel: {key: {"timestamp": 90}}})
    assert c.data["shadows"]["light-0"][channel][field] == 50
    await _report(c, 6, {channel: {key: None}}, meta={channel: {key: {"timestamp": 110}}})
    assert c.data["shadows"]["light-0"][channel].get(field) is None


async def test_humidity_uses_selected_alias_timestamp(hass: HomeAssistant) -> None:
    c = _device(hass, "VSHUMH09")
    await _report(c, 4, {"hmdf": {"targetHumi": 5500}}, meta={"hmdf": {"targetHumi": {"timestamp": 100}}})
    await _report(c, 5, {"hmdf": {"targetHumi": -6666, "auto": {"tHumi": 6500}}},
                  meta={"hmdf": {"targetHumi": {"timestamp": 110}, "auto": {"tHumi": {"timestamp": 90}}}})
    assert VivosunH09HumidifierEntity(c, "light-0").target_humidity == 55


async def test_sparse_climate_aliases_share_order(hass: HomeAssistant) -> None:
    c = _device(hass, "VSHUMH09")
    h09 = VivosunH09HumidifierEntity(c, "light-0")
    await _report(c, 4, {"hmdf": {"mode": 1, "manu": {"lv": 0}, "auto": {"tHumi": 5500}}})
    await _report(c, 3, {"hmdf": {"lv": 100, "targetHumi": 6500}}, kind="get/accepted")
    assert h09.is_on is False
    assert h09.target_humidity == 55
    c = _device(hass, "VSDRYD12")
    d12 = VivosunDehumidifierEntity(c, "light-0")
    await _report(c, 5, {"dhmdf": {"pause": 1}})
    await _report(c, 4, {"dhmdf": {"pause": 0, "auto": {"tHumi": 6000}}})
    assert d12.is_on is False
    assert d12.target_humidity == 60


@pytest.mark.parametrize(("model", "port"), [("VSPLUGA10", "plug1"), ("VSCTLY18", "usb1")])
async def test_late_manual_status_cannot_authorize_port(
    hass: HomeAssistant, model: str, port: str,
) -> None:
    c = _device(hass, model)
    entity = VivosunPortSwitch(c, "light-0", port, model)
    await _report(c, 14, {port: {"inPlan": 1, "lv": 0}})
    await _report(c, 13, {port: {"inPlan": 0, "mode": 0, "lv": 100}}, kind="get/accepted")
    assert entity.is_on is False
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()


async def test_controller_supplementary_fields_and_connection(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCTLE42A")
    await _report(c, 8, {"connected": 1, "cFan": {"osc": 0}, "dFan": {"auto": {"tMax": 2400}},
                         "light": {"spec": 50, "inPlan": 1}})
    await _report(c, 7, {"connected": 0, "cFan": {"osc": 1}, "dFan": {"auto": {"tMax": 3000, "hMax": 6000}},
                         "light": {"spec": 20, "inPlan": 0}}, kind="update/documents")
    shadow = c.data["shadows"]["light-0"]
    assert shadow["connection"]["connected"] is True
    assert shadow["cFan"]["oscillating"] is False
    assert shadow["dFan"]["auto"] == {"tMax": 2400, "hMax": 6000}
    assert shadow["light"]["spectrum"] == 50
    assert shadow["light"]["in_plan"] is True


async def test_reselected_terminal_cannot_restore_previous_spectrum(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCTL002")
    await _report(c, 9, {"ctrlTyp": 2, "light": {"spec": 50}})
    assert c.data["shadows"]["light-0"]["light"]["spectrum"] == 50
    await _report(c, 10, {"ctrlTyp": 4})
    await _report(c, 11, {"ctrlTyp": 2, "light": {"inPlan": 0}})
    assert "spectrum" not in c.data["shadows"]["light-0"]["light"]
    await _report(c, 10, {"light": {"spec": 20}})
    assert "spectrum" not in c.data["shadows"]["light-0"]["light"]
    await _report(c, 11, {"light": {"spec": 100}})
    assert c.data["shadows"]["light-0"]["light"]["spectrum"] == 100


async def test_reselection_accepts_same_version_snapshot(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCTL002")
    await _report(c, 9, {"ctrlTyp": 2, "light": {"spec": 50}})
    await _report(c, 10, {"ctrlTyp": 4})
    await _report(c, 11, {"light": {"spec": 100}})
    await _report(c, 11, {"ctrlTyp": 2})
    await _report(c, 11, {"light": {"spec": 100}}, kind="get/accepted")
    assert c.data["shadows"]["light-0"]["light"]["spectrum"] == 100


async def test_unrelated_light_level_does_not_discard_delayed_spectrum(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCTLE42A")
    await _report(c, 9, {"light": {"lv": 0}})
    await _report(c, 8, {"light": {"lv": 80, "spec": 50}})
    assert c.data["shadows"]["light-0"]["light"] == {"level": 0, "spectrum": 50}


async def test_old_shadow_cannot_undo_channel_recovery(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCTLE42A")
    await _report(c, 9, {"connected": 0})
    await c._handle_mqtt_publish("topic/0/channel/app", b'{"inTemp":2100}', 1)
    await _report(c, 8, {"connected": 0}, kind="get/accepted")
    assert c.data["shadows"]["light-0"]["connection"]["connected"] is True


async def test_legacy_heater_target_ignores_desired_echo_and_delayed_get(hass: HomeAssistant) -> None:
    c = _device(hass, "VSHT001")
    await _report(c, 12, {"heat": {"targetTemp": 2100}})
    echo = {"version": 13, "state": {"desired": {"heat": {"targetTemp": 2400}}}}
    await _receive(c, "thing-0", "update/accepted", echo)
    await _report(c, 10, {"heat": {"targetTemp": 2500, "on": 0}}, kind="get/accepted")
    assert c.data["shadows"]["light-0"]["heat"] == {"target_temp": 2100, "on": False}


async def test_curing_plan_uses_merged_report_only(hass: HomeAssistant) -> None:
    c = _device(hass, "VSCBC80")
    await _report(c, 11, {"ctlLock": 1, "plan": {"stage1": {"startT": 100, "contId": "A+1"}}})
    await _report(c, 12, {"plan": {"stage1": {"contId": "B+2"}}})
    await _report(c, 10, {"ctlLock": 0, "plan": {"stage1": {"startT": 0}}})
    shadow = c.data["shadows"]["light-0"]
    assert shadow["reported_supported"]["ctlLock"] == 1
    assert shadow["plan"]["active_stage"] == "stage1"
    assert shadow["plan"]["stages"]["stage1"] == {"stage_id": "B", "start_time": 100}
