"""Tests for Vivosun binary sensor platform."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from discovery_stubs import DiscoveryCoordinatorStub
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.binary_sensor import VivosunConnectionBinarySensorEntity, async_setup_entry
from custom_components.vivosun_growhub.const import DOMAIN
from custom_components.vivosun_growhub.models import DeviceInfo, MqttRoute, RuntimeData
from custom_components.vivosun_growhub.shadow import parse_shadow_document

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_DEV_ID = "dev-1"


class _StubCoordinator(DiscoveryCoordinatorStub):
    def __init__(self, model: str = "VSCTLE42A", device_type: str = "controller") -> None:
        self.data: dict[str, object] = {}
        self._device = DeviceInfo(
            device_id=_DEV_ID,
            model=model,
            mqtt_route=MqttRoute(f"vivosun-{model}-acc-dev-1", "prefix"),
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


def _make_entity(coordinator: _StubCoordinator) -> VivosunConnectionBinarySensorEntity:
    return VivosunConnectionBinarySensorEntity(cast("object", coordinator), _DEV_ID)


async def test_binary_sensor_setup_creates_one_entity(hass: HomeAssistant) -> None:
    coordinator = _StubCoordinator()
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    runtime = RuntimeData(entry_id=entry.entry_id, coordinator=cast("object", coordinator))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    added: list[VivosunConnectionBinarySensorEntity] = []

    def _add(entities: list[VivosunConnectionBinarySensorEntity]) -> None:
        added.extend(entities)

    await async_setup_entry(hass, entry, _add)

    assert len(added) == 1
    assert added[0].unique_id == f"vivosun_growhub_{_DEV_ID}_connected"


@pytest.mark.parametrize("model", ["VSHUMH05", "VSHUMH05X", "VSHUMH09", "VSCTLY18"])
async def test_low_water_binary_sensor_is_h05_only(hass: HomeAssistant, model: str) -> None:
    coordinator = _StubCoordinator(model, "controller" if model == "VSCTLY18" else "humidifier")
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=cast("object", coordinator)
    )

    added: list[BinarySensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    assert [entity.unique_id for entity in added] == (
        ["vivosun_growhub_dev-1_connected", "vivosun_growhub_dev-1_low_water"]
        if model == "VSHUMH05" else ["vivosun_growhub_dev-1_connected"]
    )
    if model != "VSHUMH05":
        return

    low_water = added[1]
    assert low_water.name == "Low Water"
    assert low_water.device_class == BinarySensorDeviceClass.PROBLEM
    assert low_water.device_info.identifiers == {(DOMAIN, _DEV_ID)}

    for hmdf, expected in (({"mode": 2}, None), ({"waterWarn": 1}, True), ({"waterWarn": 0}, False)):
        coordinator.data = {
            "shadows": {_DEV_ID: parse_shadow_document({"state": {"reported": {"hmdf": hmdf}}})},
            "sensors": {_DEV_ID: {"waterLv": 20000, "pHumi": 6065}},
        }
        assert low_water.available is True
        assert low_water.is_on is expected

    coordinator.data = {"shadows": {_DEV_ID: {"connection": {"connected": False}}}}
    assert low_water.available is False
    coordinator.data = {}
    coordinator.is_mqtt_connected = False
    assert low_water.available is False


async def test_binary_sensor_connected_mapping_and_device_class() -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {"shadows": {_DEV_ID: {"connection": {"connected": True}}}}
    entity = _make_entity(coordinator)

    assert entity.device_class == BinarySensorDeviceClass.CONNECTIVITY
    assert entity.is_on is True
    assert entity.available is True

    coordinator.data = {"shadows": {_DEV_ID: {"connection": {"connected": False}}}}
    assert entity.is_on is False
    assert entity.available is True


async def test_binary_sensor_missing_connected_maps_unknown_and_availability_behavior() -> None:
    coordinator = _StubCoordinator()
    coordinator.data = {"shadows": {_DEV_ID: {"connection": {}}}}
    entity = _make_entity(coordinator)

    assert entity.is_on is None
    assert entity.available is True

    coordinator.is_mqtt_connected = False
    assert entity.available is False


@pytest.mark.parametrize(("model", "device_type"), [("VSSBS40", "vseed"), ("VSCTLE42A", "controller")])
async def test_heater_binary_sensor_is_vseed_only(hass: HomeAssistant, model: str, device_type: str) -> None:
    coordinator = _StubCoordinator(model, device_type)
    entry = MockConfigEntry(domain=DOMAIN, title="t", data={})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id, coordinator=cast("object", coordinator)
    )
    added: list[BinarySensorEntity] = []
    await async_setup_entry(hass, entry, added.extend)
    heaters = [entity for entity in added if entity.unique_id == f"vivosun_growhub_{_DEV_ID}_seed_heater"]
    assert len(heaters) == (1 if device_type == "vseed" else 0)
    if heaters:
        assert (heaters[0].name, heaters[0].device_class) == ("Heater", BinarySensorDeviceClass.RUNNING)
