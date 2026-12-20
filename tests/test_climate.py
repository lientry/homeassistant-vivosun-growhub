"""Tests for Vivosun climate platform."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest
from discovery_stubs import DiscoveryCoordinatorStub
from homeassistant.components.climate.const import ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, UnitSystem
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.climate import (
    VivosunAirConditionerClimateEntity,
    VivosunHeaterClimateEntity,
    async_setup_entry,
)
from custom_components.vivosun_growhub.const import DOMAIN, MODE_AUTO, MODE_MANUAL
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData
from custom_components.vivosun_growhub.shadow import (
    build_heat_mode_payload,
    build_heat_on_payload,
    build_heat_target_payload,
    parse_shadow_document,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity import Entity

    from custom_components.vivosun_growhub.coordinator import VivosunCoordinator

_DEV_ID = "heater-1"


class _StubCoordinator(DiscoveryCoordinatorStub):
    def __init__(self, model: str = "VSHEATW70") -> None:
        self.data: dict[str, object] = {}
        self._device = DeviceInfo(
            device_id=_DEV_ID,
            model=model,
            mqtt_route=MqttRoute(f"vivosun-{model}-acc-heater-1", "prefix/heater"),
            name=f"AeroFlux {model}",
            online=True,
            scene_id=66078,
            device_type="heater",
        )
        self.is_mqtt_connected = True
        self.async_publish_shadow_update = AsyncMock()

    @property
    def devices(self) -> list[DeviceInfo]:
        return [self._device]

    def get_device(self, device_id: str) -> DeviceInfo | None:
        if device_id == self._device.device_id:
            return self._device
        return None

    def async_add_listener(self, callback: object, context: object | None = None) -> object:
        """Accept native entity registration without coordinator transport."""
        return lambda: None


def _make_entity(
    coordinator: _StubCoordinator, *, temp_unit: str = "celsius"
) -> VivosunHeaterClimateEntity:
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={}, options={"temp_unit": temp_unit})
    return VivosunHeaterClimateEntity(cast("VivosunCoordinator", coordinator), entry, _DEV_ID)


async def test_climate_setup_creates_one_entity(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("VivosunCoordinator", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunHeaterClimateEntity] = []

    def _add(new_entities: Iterable[Entity], update_before_add: bool = False) -> None:
        _ = update_before_add
        added.extend(cast("Iterable[VivosunHeaterClimateEntity]", new_entities))

    await async_setup_entry(hass, entry, _add)

    assert len(added) == 1
    assert added[0].unique_id == f"vivosun_growhub_{_DEV_ID}_climate"


async def test_climate_state_mapping_in_celsius() -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {
        "shadows": {
            _DEV_ID: {
                "heat": {
                    "on": True,
                    "state": 1,
                    "mode": MODE_AUTO,
                    "target_temp": 2350,
                    "level": 7,
                },
                "connection": {"connected": True},
            }
        },
        "sensors": {_DEV_ID: {"pTemp": 2175}},
    }
    entity = _make_entity(coordinator)

    assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.hvac_action == HVACAction.HEATING
    assert entity.native_target_temperature == 23.5
    assert entity.native_current_temperature == 21.75
    assert entity.preset_mode == "auto"
    assert entity.extra_state_attributes == {"level": 7}
    assert entity.available is True
    assert entity.device_info.get("model") == "VSHEATW70"


async def test_climate_stored_unit_preference_does_not_change_native_temperatures() -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {
        "shadows": {_DEV_ID: {"heat": {"on": True, "state": 0, "mode": MODE_MANUAL, "target_temp": 2350}}},
        "sensors": {_DEV_ID: {"pTemp": 2175}},
    }
    entity = _make_entity(coordinator, temp_unit="fahrenheit")

    assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.hvac_action == HVACAction.IDLE
    assert entity.native_target_temperature == 23.5
    assert entity.native_current_temperature == 21.75
    assert entity.preset_mode == "manual"


async def test_climate_native_bounds_are_celsius_even_with_legacy_option() -> None:
    coordinator = _StubCoordinator()
    entity = _make_entity(coordinator, temp_unit="fahrenheit")

    assert entity.min_temp == 0
    assert entity.max_temp == 40
    assert entity.target_temperature_step == 1


async def test_climate_commands_publish_expected_shadow_payloads() -> None:
    coordinator = _StubCoordinator()
    entity = _make_entity(coordinator)

    await entity.async_set_hvac_mode(HVACMode.HEAT)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_on_payload(True), device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_turn_off()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_on_payload(False), device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_set_temperature(temperature=23.5)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_target_payload(2350), device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    entity_f = _make_entity(coordinator, temp_unit="fahrenheit")
    await entity_f.async_set_temperature(temperature=25.0)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_target_payload(2500), device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_set_preset_mode("auto")
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_mode_payload(MODE_AUTO), device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_set_preset_mode("manual")
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_mode_payload(MODE_MANUAL), device_id=_DEV_ID
    )


async def test_c08_cooling_climate_from_captured_shadow(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    coordinator._device = DeviceInfo(
        device_id=_DEV_ID,
        model='VSACA08',
        mqtt_route=MqttRoute("vivosun-VSACA08-acc-device-1", "prefix/ac"),
        name="AeroLush C08",
        online=True,
        scene_id=66078,
        device_type="air_conditioner",
    )
    coordinator.data = {
        "shadows": {_DEV_ID: {"aircd": {
            "state": 1, "func": 1, "pause": 0,
            "target_temp": 2399, "min_target_temp": 1600, "wind_level": 50,
        }}},
        "sensors": {_DEV_ID: {"pTemp": 2175, "pHumi": 6125}},
    }
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=cast("VivosunCoordinator", coordinator)
    )
    added: list[Entity] = []
    await async_setup_entry(hass, entry, added.extend)
    assert len(added) == 1
    assert isinstance(added[0], VivosunAirConditionerClimateEntity)
    ac = added[0]

    assert ac.hvac_modes == [HVACMode.OFF, HVACMode.COOL]
    assert ac.hvac_mode == HVACMode.COOL
    assert ac.hvac_action == HVACAction.COOLING
    assert ac.native_target_temperature == 23.99
    assert ac.min_temp == 16.0
    assert ac.native_current_temperature == 21.75
    assert ac.current_humidity == 61.25

    await ac.async_set_hvac_mode(HVACMode.COOL)
    coordinator.async_publish_shadow_update.assert_awaited_with(
        {"state": {"desired": {"aircd": {"state": 1, "func": 1}}}},
        device_id=_DEV_ID,
    )
    coordinator.async_publish_shadow_update.reset_mock()
    await ac.async_set_temperature(temperature=23.5)
    coordinator.async_publish_shadow_update.assert_awaited_with(
        {"state": {"desired": {"aircd": {"tTemp": 2350}}}},
        device_id=_DEV_ID,
    )
    coordinator.async_publish_shadow_update.reset_mock()
    await ac.async_turn_off()
    coordinator.async_publish_shadow_update.assert_awaited_with(
        {"state": {"desired": {"aircd": {"state": 0}}}},
        device_id=_DEV_ID,
    )
    coordinator.async_publish_shadow_update.reset_mock()
    await ac.async_set_hvac_mode(HVACMode.DRY)
    coordinator.async_publish_shadow_update.assert_not_awaited()

    coordinator.data["shadows"] = {_DEV_ID: {"aircd": {"state": 1, "func": 3}}}
    assert ac.hvac_mode is None  # Unsupported mode must not appear as cooling.

    ac_f = VivosunAirConditionerClimateEntity(
        cast("VivosunCoordinator", coordinator),
        MockConfigEntry(domain=DOMAIN, title="t", data={}, options={"temp_unit": "fahrenheit"}),
        _DEV_ID,
    )
    await ac_f.async_set_temperature(temperature=25)
    coordinator.async_publish_shadow_update.assert_awaited_with(
        {"state": {"desired": {"aircd": {"tTemp": 2500}}}},
        device_id=_DEV_ID,
    )


@pytest.mark.parametrize(
    ("device_type", "units", "expected", "input_temperature", "payload"),
    [
        ("heater", METRIC_SYSTEM, (21.8, 23.5, 0.0, 40.0, "°C"), 25.0, {"heat": {"targetTemp": 2500}}),
        ("heater", US_CUSTOMARY_SYSTEM, (71.0, 74.0, 32.0, 104.0, "°F"), 77.0, {"heat": {"targetTemp": 2500}}),
        ("air_conditioner", METRIC_SYSTEM, (21.8, 24.0, 19.5, 32.0, "°C"), 25.0, {"aircd": {"tTemp": 2500}}),
        ("air_conditioner", US_CUSTOMARY_SYSTEM, (71.0, 75.0, 67.0, 90.0, "°F"), 77.0, {"aircd": {"tTemp": 2500}}),
    ],
)
async def test_native_platform_climate_display_and_service_convert_exactly_once(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    device_type: str,
    units: UnitSystem,
    expected: tuple[float, float, float, float, str],
    input_temperature: float,
    payload: dict[str, dict[str, int]],
) -> None:
    """Exercise November's real state and service conversion, not manual unit arithmetic."""
    hass.config.units = units
    coordinator = _StubCoordinator()
    if device_type == "air_conditioner":
        coordinator._device = DeviceInfo(
            _DEV_ID,
            "VSACA08",
            MqttRoute("vivosun-VSACA08-acc-device-1", "prefix/ac"),
            "AeroLush C08",
            True,
            66078,
            device_type,
        )
        coordinator.data = {
            "shadows": {_DEV_ID: {"aircd": {
                "state": 1, "func": 1, "target_temp": 2399, "min_target_temp": 1950,
            }}},
            "sensors": {_DEV_ID: {"pTemp": 2175}},
        }
        entity = VivosunAirConditionerClimateEntity(
            cast("VivosunCoordinator", coordinator), MockConfigEntry(domain=DOMAIN, data={}), _DEV_ID,
        )
    else:
        coordinator.data = {
            "shadows": {_DEV_ID: {"heat": {"on": True, "state": 1, "target_temp": 2350}}},
            "sensors": {_DEV_ID: {"pTemp": 2175}},
        }
        entity = _make_entity(coordinator, temp_unit="fahrenheit")

    assert await async_setup_component(hass, "climate", {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="climate",
        platform_name="vivosun_growhub", platform=None,
        scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    try:
        with caplog.at_level(logging.WARNING):
            await platform.async_add_entities([entity])
            await hass.async_block_till_done()
        assert entity.entity_id is not None
        state = hass.states.get(entity.entity_id)
        assert state is not None
        current, target, minimum, maximum, unit = expected
        assert state.attributes["current_temperature"] == current
        assert state.attributes["temperature"] == target
        assert state.attributes["temperature_unit"] == unit
        assert state.attributes["min_temp"] == minimum
        assert state.attributes["max_temp"] == maximum
        assert state.attributes["target_temp_step"] == 1
        assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
        assert not [
            record.message for record in caplog.records
            if "deprecated" in record.message.lower() and "vivosun" in record.message.lower()
        ]

        await hass.services.async_call(
            "climate", "set_temperature", {"entity_id": entity.entity_id, "temperature": input_temperature},
            blocking=True,
        )
        coordinator.async_publish_shadow_update.assert_awaited_once_with(
            {"state": {"desired": payload}}, device_id=_DEV_ID,
        )
    finally:
        await platform.async_reset()


@pytest.mark.parametrize("device_type", ["heater", "air_conditioner"])
async def test_climate_native_missing_boolean_and_sentinel_values_are_unavailable(device_type: str) -> None:
    coordinator = _StubCoordinator()
    if device_type == "air_conditioner":
        entity = VivosunAirConditionerClimateEntity(
            cast("VivosunCoordinator", coordinator), MockConfigEntry(domain=DOMAIN, data={}), _DEV_ID,
        )
        key = "aircd"
    else:
        entity = _make_entity(coordinator)
        key = "heat"
    for invalid in (-6666, True, False, None, "25"):
        coordinator.data = {
            "shadows": {_DEV_ID: {key: {"target_temp": invalid, "min_target_temp": invalid}}},
            "sensors": {_DEV_ID: {"pTemp": invalid}},
        }
        assert entity.native_target_temperature is None
        assert entity.native_current_temperature is None
        if device_type == "air_conditioner":
            assert entity.min_temp == 16.0
    coordinator.data = {"shadows": {_DEV_ID: {key: {}}}, "sensors": {_DEV_ID: {}}}
    assert entity.native_target_temperature is None
    assert entity.native_current_temperature is None
    await entity.async_set_temperature(temperature=True)
    await entity.async_set_temperature(temperature="77")
    coordinator.async_publish_shadow_update.assert_not_awaited()


@pytest.mark.parametrize(
    ("device_type", "invalid_fahrenheit"), [("heater", 105.0), ("air_conditioner", 66.0)],
)
async def test_native_service_rejects_out_of_range_before_publishing(
    hass: HomeAssistant, device_type: str, invalid_fahrenheit: float,
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    coordinator = _StubCoordinator()
    if device_type == "heater":
        entity = _make_entity(coordinator)
    else:
        coordinator.data = {"shadows": {_DEV_ID: {"aircd": {"min_target_temp": 1950}}}}
        coordinator._device = DeviceInfo(
            _DEV_ID, 'VSACA08', MqttRoute("vivosun-VSACA08-acc-device-1", "prefix/ac"), "AeroLush C08", True, 66078,
            "air_conditioner",
        )
        entity = VivosunAirConditionerClimateEntity(
            cast("VivosunCoordinator", coordinator), MockConfigEntry(domain=DOMAIN, data={}), _DEV_ID,
        )
    assert await async_setup_component(hass, "climate", {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="climate",
        platform_name="vivosun_growhub", platform=None,
        scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    try:
        await platform.async_add_entities([entity])
        await hass.async_block_till_done()
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": entity.entity_id, "temperature": invalid_fahrenheit}, blocking=True,
            )
        coordinator.async_publish_shadow_update.assert_not_awaited()
    finally:
        await platform.async_reset()


# Reported ``heat`` slice captured from a standalone AeroFlux (model token VSHTW72,
# no GrowHub) via support capture: power is ``state`` and the target is ``tTemp``.
_W72_REPORTED_HEAT: dict[str, object] = {
    "mode": 0, "inPlan": 0, "state": 1, "pause": 0, "paStat": 0, "lvMax": 80, "tTemp": 1670,
    "tStep": 30, "tVpd": 100, "vpdStep": 1, "vpdSwit": 0, "minTemp": 1600, "maxTemp": 2800, "timeStep": 60,
}


def _aeroflux_coordinator(
    model: str = "VSHTW72", output: int | None = None, **heat_overrides: object,
) -> _StubCoordinator:
    coordinator = _StubCoordinator(model)
    parsed = parse_shadow_document(
        {"state": {"reported": {"connected": True, "heat": {**_W72_REPORTED_HEAT, **heat_overrides}}}},
        heater_uses_state_power=True,
    )
    coordinator.data = {
        "shadows": {_DEV_ID: parsed},
        "sensors": {_DEV_ID: {"pTemp": 1648, "heat.lv": output}},
    }
    return coordinator


@pytest.mark.parametrize("model", ["VSHTW70", "VSHTW72"])
async def test_state_power_heater_maps_state_and_ttemp(model: str) -> None:
    entity = _make_entity(_aeroflux_coordinator(model))

    assert entity.hvac_mode == HVACMode.HEAT
    assert entity.hvac_action is None
    assert entity.native_target_temperature == 16.7
    assert entity.native_current_temperature == 16.48
    assert entity.preset_mode is None

    off = _make_entity(_aeroflux_coordinator(model, state=0))
    assert off.hvac_mode == HVACMode.OFF
    assert off.hvac_action == HVACAction.OFF


@pytest.mark.parametrize("model", ["VSHTW70", "VSHTW72"])
async def test_aeroflux_rejects_legacy_presets(hass: HomeAssistant, model: str) -> None:
    coordinator = _aeroflux_coordinator(model, mode=1)
    entity = _make_entity(coordinator)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "climate", {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="climate", platform_name=DOMAIN,
        platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    platform.config_entry = entry
    try:
        await platform.async_add_entities([entity])
        assert not entity.supported_features & ClimateEntityFeature.PRESET_MODE
        assert entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
        assert not entity.preset_modes
        assert entity.preset_mode is None
        for preset in ("auto", "manual"):
            with pytest.raises(ServiceValidationError):
                await entity.async_set_preset_mode(preset)
            with pytest.raises(ServiceValidationError):
                await hass.services.async_call(
                    "climate", "set_preset_mode", {"entity_id": entity.entity_id, "preset_mode": preset},
                    blocking=True,
                )
        coordinator.async_publish_shadow_update.assert_not_awaited()
    finally:
        await platform.async_reset()


@pytest.mark.parametrize("model", ["VSHTW70", "VSHTW72"])
async def test_state_power_heater_publishes_state_and_ttemp(model: str) -> None:
    coordinator = _aeroflux_coordinator(model)
    entity = _make_entity(coordinator)

    await entity.async_set_hvac_mode(HVACMode.HEAT)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"heat": {"state": 1}}}}, device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_turn_off()
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"heat": {"state": 0}}}}, device_id=_DEV_ID
    )

    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_set_temperature(temperature=14.44)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        {"state": {"desired": {"heat": {"tTemp": 1444}}}}, device_id=_DEV_ID
    )


@pytest.mark.parametrize(
    ("units", "request_temp", "wire"), [(US_CUSTOMARY_SYSTEM, 74, 2333), (METRIC_SYSTEM, 23, 2300)],
)
async def test_aeroflux_control_basis(
    hass: HomeAssistant, units: UnitSystem, request_temp: int, wire: int,
) -> None:
    hass.config.units = units
    coordinator = _aeroflux_coordinator("VSHTW70", tTemp=2389, vpdSwit=1, minTemp=2110, maxTemp=2445)
    heater = _make_entity(coordinator)
    assert await async_setup_component(hass, "climate", {})
    platform = EntityPlatform(
        hass=hass, logger=logging.getLogger(__name__), domain="climate", platform_name=DOMAIN,
        platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None,
    )
    try:
        await platform.async_add_entities([heater])
        request = {"entity_id": heater.entity_id, "temperature": request_temp}
        attrs = hass.states.get(heater.entity_id).attributes
        assert attrs["control_basis"] == "vpd" and attrs["target_vpd_kpa"] == 1
        assert (attrs["vpd_min_temperature_c"], attrs["vpd_max_temperature_c"]) == (21.1, 24.45)
        assert attrs.get("temperature") is None
        assert not attrs["supported_features"] & ClimateEntityFeature.TARGET_TEMPERATURE
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call("climate", "set_temperature", request, blocking=True)
        for overrides in ({"vpdSwit": True}, {"vpdSwit": None}, {"vpdSwit": 2}, {"inPlan": 1}):
            coordinator.data = _aeroflux_coordinator("VSHTW70", **overrides).data
            with pytest.raises(ServiceValidationError):
                await heater.async_set_temperature(temperature=22)
        coordinator.async_publish_shadow_update.assert_not_awaited()
        coordinator.data = _aeroflux_coordinator("VSHTW70", tTemp=2389).data
        heater.async_write_ha_state()
        assert hass.states.get(heater.entity_id).attributes["control_basis"] == "temperature"
        await hass.services.async_call("climate", "set_temperature", request, blocking=True)
        coordinator.async_publish_shadow_update.assert_awaited_once_with(
            {"state": {"desired": {"heat": {"tTemp": wire}}}}, device_id=_DEV_ID,
        )
    finally:
        await platform.async_reset()


async def test_heater_without_ttemp_keeps_on_and_target_temp_commands() -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {"shadows": {_DEV_ID: {"heat": {"on": True, "state": 1, "target_temp": 2350}}}}
    entity = _make_entity(coordinator)

    await entity.async_set_hvac_mode(HVACMode.OFF)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_on_payload(False), device_id=_DEV_ID
    )
    coordinator.async_publish_shadow_update.reset_mock()
    await entity.async_set_temperature(temperature=23.5)
    coordinator.async_publish_shadow_update.assert_awaited_once_with(
        build_heat_target_payload(2350), device_id=_DEV_ID
    )


async def test_state_power_heater_action_follows_output_level() -> None:
    assert _make_entity(_aeroflux_coordinator(output=20)).hvac_action == HVACAction.HEATING
    assert _make_entity(_aeroflux_coordinator(output=0)).hvac_action == HVACAction.IDLE
    assert _make_entity(_aeroflux_coordinator(output=None)).hvac_action is None
    assert _make_entity(_aeroflux_coordinator(output=80, state=0)).hvac_action == HVACAction.OFF
    assert _make_entity(_aeroflux_coordinator(output=20, model="VSHTW70")).hvac_action == HVACAction.HEATING
    assert _make_entity(_aeroflux_coordinator(output=0, model="VSHTW70")).hvac_action == HVACAction.IDLE
