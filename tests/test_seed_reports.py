import json
from dataclasses import replace

from homeassistant.core import HomeAssistant
from test_vseed import _real_coordinator, _receive_seed

from custom_components.vivosun_growhub.models import MqttRoute
from custom_components.vivosun_growhub.vseed import reported_seed


def report(version: int | None, **seed: object) -> dict[str, object]:
    return {"version": version, "state": {"reported": {"seed": seed}}}


async def test_sparse_seed_reports_across_reconnect(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    latest = report(13, quickAct={"waterTime": 0}, wtpumpLv=0, lackWater=2, stage1={"pumpDailyRuns": 1})
    stale = report(12, quickAct={"waterTime": 600}, wtpumpLv=100, lackWater=0, stage1={"pumpDailyRuns": 4, "lgtEn": 1})
    await _receive_seed(coordinator, "update/accepted", latest)
    await coordinator._disconnect_mqtt_client()
    coordinator._build_topic_maps()
    await _receive_seed(coordinator, "get/accepted", stale)
    await _receive_seed(coordinator, "update/documents", {"current": stale})
    await _receive_seed(coordinator, "update/accepted", report(None, lackWater=0))
    assert reported_seed(coordinator, "device-1") == {
        "quickAct": {"waterTime": 0}, "wtpumpLv": 0, "lackWater": 2, "stage1": {"pumpDailyRuns": 1, "lgtEn": 1},
    }
    old_route = coordinator._devices[0].mqtt_route
    assert old_route is not None
    route = MqttRoute("id-VSSBS40-2", "thing/2")
    coordinator._devices = [replace(coordinator._devices[0], mqtt_route=route)]
    coordinator._build_topic_maps()
    coordinator._reset_shadow_route("device-1", old_route.thing)
    await coordinator._handle_mqtt_publish(
        f"$aws/things/{route.thing}/shadow/get/accepted", json.dumps(report(1, lackWater=0)).encode(), 1,
    )
    await _receive_seed(coordinator, "update/accepted", latest)
    assert reported_seed(coordinator, "device-1") == {"lackWater": 0}


async def test_rejected_parent_keeps_all_children(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "update/accepted", report(10, quickAct={"waterTime": 60}))
    await _receive_seed(coordinator, "update/accepted", report(12, quickAct={"lightTime": 120}))
    await _receive_seed(coordinator, "get/accepted", report(11, quickAct=0))
    assert reported_seed(coordinator, "device-1")["quickAct"] == {"waterTime": 60, "lightTime": 120}
    await _receive_seed(coordinator, "update/accepted", report(13, quickAct=0))
    assert reported_seed(coordinator, "device-1")["quickAct"] == 0


async def test_cleared_child_blocks_older_scalar(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "update/accepted", report(12, quickAct={"waterTime": None}))
    await _receive_seed(coordinator, "get/accepted", report(11, quickAct=1))
    assert "quickAct" not in reported_seed(coordinator, "device-1")
    await _receive_seed(coordinator, "update/accepted", report(13, quickAct={"waterTime": 60}))
    assert reported_seed(coordinator, "device-1")["quickAct"] == {"waterTime": 60}


async def test_invalid_pump_readings_clear_without_replaying_old_values(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    old = report(11, heaterLv=100, wtpumpLv=0, curParams={"pumpEn": 1, "pumpDailyRuns": 4},
                 stage2={"pumpDailyRuns": 2, "pumpEn": 0})
    await _receive_seed(coordinator, "get/accepted", old)
    invalid = report(12, heaterLv=101, wtpumpLv=100, curParams={"pumpEn": -1, "pumpDailyRuns": 99},
                     stage2={"pumpDailyRuns": True})
    await _receive_seed(coordinator, "update/accepted", invalid)
    await _receive_seed(coordinator, "get/accepted", old)
    assert reported_seed(coordinator, "device-1") == {"wtpumpLv": 100, "stage2": {"pumpEn": 0}}


async def test_initial_stage_excludes_older_replayed_parameters(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "update/accepted", report(14, state=3))
    await _receive_seed(coordinator, "get/accepted", report(12, state=1, curParams={"pumpEn": 1}))
    assert reported_seed(coordinator, "device-1") == {"state": 3}


async def test_initial_stage_checks_each_parameter_timestamp(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    initial = report(14, state=3, curParams={"pumpEn": 1, "pumpDailyRuns": 2})
    initial["metadata"] = {"reported": {"seed": {
        "state": {"timestamp": 200},
        "curParams": {"pumpEn": {"timestamp": 100}, "pumpDailyRuns": {"timestamp": 201}},
    }}}
    await _receive_seed(coordinator, "get/accepted", initial)
    assert reported_seed(coordinator, "device-1") == {"state": 3, "curParams": {"pumpDailyRuns": 2}}


async def test_sparse_stage_keeps_newer_parameters_from_earlier_document(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    params = report(13, curParams={"pumpEn": 1})
    params["metadata"] = {"reported": {"seed": {"curParams": {"pumpEn": {"timestamp": 201}}}}}
    await _receive_seed(coordinator, "update/accepted", params)
    stage = report(14, state=3)
    stage["metadata"] = {"reported": {"seed": {"state": {"timestamp": 200}}}}
    await _receive_seed(coordinator, "get/accepted", stage)
    assert reported_seed(coordinator, "device-1") == {"state": 3, "curParams": {"pumpEn": 1}}


async def test_stage_compares_observed_times_not_retained_floors(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    old = report(13, curParams={"pumpEn": 1})
    old["metadata"] = {"reported": {"seed": {"curParams": {"pumpEn": {"timestamp": 100}}}}}
    await _receive_seed(coordinator, "update/accepted", old)
    await _receive_seed(coordinator, "update/accepted", report(15, curParams={"pumpEn": 0}))
    delayed = report(14, state=3)
    delayed["metadata"] = {"reported": {"seed": {"state": {"timestamp": 200}}}}
    await _receive_seed(coordinator, "get/accepted", delayed)
    assert reported_seed(coordinator, "device-1")["curParams"] == {"pumpEn": 0}


async def test_repeated_stage_preserves_unseen_settings_from_same_stage(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "update/accepted", report(10, state=1))
    await _receive_seed(coordinator, "update/accepted", report(12, state=1, curParams={"lgtLv": 50}))
    await _receive_seed(coordinator, "get/accepted", report(11, curParams={"pumpEn": 1, "lgtLv": 75}))
    await _receive_seed(coordinator, "get/accepted", report(11, state=2, curParams={"pumpDailyRuns": 3}))
    assert reported_seed(coordinator, "device-1") == {"state": 1, "curParams": {"pumpEn": 1, "lgtLv": 50}}


async def test_repeated_stage_remembers_time_across_unstamped_reports(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    initial = report(10, state=1, curParams={"pumpEn": 1})
    initial["metadata"] = {"reported": {"seed": {
        "state": {"timestamp": 100}, "curParams": {"pumpEn": {"timestamp": 100}},
    }}}
    await _receive_seed(coordinator, "get/accepted", initial)
    await _receive_seed(coordinator, "update/accepted", report(11, state=1))
    await _receive_seed(coordinator, "update/accepted", report(12, curParams={"pumpEn": 0}))
    repeat = report(13, state=1)
    repeat["metadata"] = {"reported": {"seed": {"state": {"timestamp": 100}}}}
    await _receive_seed(coordinator, "get/accepted", repeat)
    assert reported_seed(coordinator, "device-1")["curParams"] == {"pumpEn": 0}


async def test_changed_shape_and_repeated_stage_boundary(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    first = report(10, state=1, quickAct={"waterTime": 600}, curParams={"pumpEn": 1})
    first["metadata"] = {"reported": {"seed": {"state": {"timestamp": 100}}}}
    await _receive_seed(coordinator, "get/accepted", first)
    await _receive_seed(coordinator, "update/accepted", report(11, quickAct=0, curParams=0))
    await _receive_seed(coordinator, "update/accepted", report(12, curParams={"pumpEn": 0}))
    assert reported_seed(coordinator, "device-1")["curParams"] == {"pumpEn": 0}
    assert not isinstance(reported_seed(coordinator, "device-1").get("quickAct"), dict)
    later = report(14, state=1, curParams={"pumpEn": 1})
    later["metadata"] = {"reported": {"seed": {
        "state": {"timestamp": 300}, "curParams": {"pumpEn": {"timestamp": 200}},
    }}}
    await _receive_seed(coordinator, "get/accepted", later)
    assert "curParams" not in reported_seed(coordinator, "device-1")


async def test_stage_boundary_and_explicit_clear(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "get/accepted", report(11, state=1, curParams={"lgtLv": 63}))
    await _receive_seed(coordinator, "update/accepted", report(12, state=1))
    await _receive_seed(coordinator, "get/accepted", report(10, curParams={"pumpEn": 1}))
    assert reported_seed(coordinator, "device-1")["curParams"] == {"lgtLv": 63}
    await _receive_seed(coordinator, "update/accepted", report(14, state=3))
    await _receive_seed(coordinator, "update/documents", {"current": report(13, state=1, curParams={"lgtEn": 1})})
    assert reported_seed(coordinator, "device-1") == {"state": 3}
    await _receive_seed(coordinator, "get/accepted", report(14, curParams={"lgtLv": 20}))
    await _receive_seed(coordinator, "update/accepted", report(14, curParams={"lgtEn": 0}))
    assert reported_seed(coordinator, "device-1")["curParams"] == {"lgtLv": 20, "lgtEn": 0}
    await _receive_seed(coordinator, "update/accepted", report(15, curParams=None))
    await _receive_seed(coordinator, "get/accepted", report(14, curParams={"pumpDailyRuns": 3}))
    assert reported_seed(coordinator, "device-1") == {"state": 3}


async def test_seed_metadata_and_new_stage_params(hass: HomeAssistant) -> None:
    coordinator = _real_coordinator(hass)
    await _receive_seed(coordinator, "get/accepted", report(10, state=1, curParams={"lgtEn": 1}))
    change = report(11, curParams={"lgtLv": 42}, state=3)
    change["metadata"] = {"reported": {"seed": {"curParams": {"lgtLv": {"timestamp": 100}}}}}
    await _receive_seed(coordinator, "update/documents", {"current": change})
    stale = report(12, curParams={"lgtLv": 99, "lgtEn": 0})
    stale["metadata"] = {"reported": {"seed": {"curParams": {"lgtLv": {"timestamp": 99}}}}}
    await _receive_seed(coordinator, "get/accepted", stale)
    assert reported_seed(coordinator, "device-1") == {"state": 3, "curParams": {"lgtLv": 42, "lgtEn": 0}}
    await _receive_seed(coordinator, "update/accepted", {"version": 13, "state": {"reported": {"seed": None}}})
    await _receive_seed(coordinator, "get/accepted", stale)
    assert reported_seed(coordinator, "device-1") == {}
