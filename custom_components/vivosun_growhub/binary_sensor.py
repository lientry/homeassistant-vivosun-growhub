"""Binary sensor platform for the Vivosun GrowHub integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import VivosunCoordinator
from .devices import MODEL_H05
from .discovery import watch_devices
from .entity_helpers import build_device_info, is_entity_available, shadow_slice
from .vseed import heating_circulation, low_water, pump_running, reported_seed
from .x42 import watch_accessory

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity_platform import AddEntitiesCallback

    from .models import DeviceInfo as VivosunDeviceInfo
    from .models import RuntimeData


def _runtime(hass: HomeAssistant, entry: ConfigEntry) -> RuntimeData:
    return cast("RuntimeData", hass.data[DOMAIN][entry.entry_id])


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Vivosun binary sensor entities from a config entry."""
    coordinator = _runtime(hass, entry).coordinator
    if coordinator is None:
        return

    def factory(device: VivosunDeviceInfo) -> list[BinarySensorEntity]:
        entities: list[BinarySensorEntity] = [VivosunConnectionBinarySensorEntity(coordinator, device.device_id)]
        if device.model_token == MODEL_H05:
            entities.append(VivosunLowWaterBinarySensorEntity(coordinator, device.device_id))
        if device.device_type == "vseed":
            entities.append(VivosunSeedHeaterBinarySensorEntity(coordinator, device.device_id))
            entities.append(VivosunSeedPumpBinarySensor(coordinator, device.device_id))
            entities.append(VivosunSeedLowWaterBinarySensor(coordinator, device.device_id))
        return entities

    watch_devices(entry, coordinator, async_add_entities, factory)
    watch_accessory(entry, coordinator, async_add_entities, "hmdf", lambda device_id: [
        VivosunLowWaterBinarySensorEntity(coordinator, device_id, paired=True),
    ])


class VivosunConnectionBinarySensorEntity(CoordinatorEntity[VivosunCoordinator], BinarySensorEntity):  # type: ignore[misc]
    """Representation of a Vivosun device cloud connected state."""

    _attr_has_entity_name = True
    _attr_name = "Connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        """Initialize the connectivity entity."""
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_connected"

    @property
    def available(self) -> bool:
        """Return entity availability."""
        return bool(self.coordinator.is_mqtt_connected)

    @property
    def device_info(self) -> DeviceInfo:
        """Return shared device info for this entity."""
        return build_device_info(self.coordinator, self._device_id)

    @property
    def is_on(self) -> bool | None:
        """Return True when the device reports connected, False when disconnected."""
        connection = shadow_slice(self.coordinator, self._device_id, "connection")
        if not connection:
            return None
        connected = connection.get("connected")
        if isinstance(connected, bool):
            return connected
        return None


class VivosunLowWaterBinarySensorEntity(CoordinatorEntity[VivosunCoordinator], BinarySensorEntity):  # type: ignore[misc]
    _attr_has_entity_name = True
    _attr_name = "Low Water"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: VivosunCoordinator, device_id: str, *, paired: bool = False) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._paired = paired
        self._attr_unique_id = f"vivosun_growhub_{device_id}_low_water"

    @property
    def available(self) -> bool:
        if self._paired:
            return self.coordinator.x42_paired(self._device_id, "hmdf")
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def is_on(self) -> bool | None:
        if self._paired:
            raw = self.coordinator.x42_value(self._device_id, ("hmdf", "waterWarn"))
            return raw == 32 if raw in (0, 32) else None
        warning = shadow_slice(self.coordinator, self._device_id, "hmdf").get("water_warning")
        return warning if isinstance(warning, bool) else None


class VivosunSeedHeaterBinarySensorEntity(CoordinatorEntity[VivosunCoordinator], BinarySensorEntity):  # type: ignore[misc]
    """S40 heater state from the reported seed.heaterLv; the device only switches it between 0 and 100."""

    _attr_has_entity_name = True
    _attr_name = "Heater"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:radiator"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_heater"

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def is_on(self) -> bool | None:
        level = reported_seed(self.coordinator, self._device_id).get("heaterLv")
        return level > 0 if type(level) is int and 0 <= level <= 100 else None


class VivosunSeedPumpBinarySensor(CoordinatorEntity[VivosunCoordinator], BinarySensorEntity):  # type: ignore[misc]
    """Whether the VSeed water pump is running now, for irrigation or heater circulation."""

    _attr_has_entity_name = True
    _attr_name = "Water Pump"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_icon = "mdi:water-pump"

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_water_pump"

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def is_on(self) -> bool | None:
        return pump_running(reported_seed(self.coordinator, self._device_id))

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        seed = reported_seed(self.coordinator, self._device_id)
        return {"pump_level": seed.get("wtpumpLv"), "heating_circulation": heating_circulation(seed)}


class VivosunSeedLowWaterBinarySensor(CoordinatorEntity[VivosunCoordinator], BinarySensorEntity):  # type: ignore[misc]
    """Whether the last VSeed pump run ran short of water (reported lackWater, checked only while pumping)."""

    _attr_has_entity_name = True
    _attr_name = "Low Water"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: VivosunCoordinator, device_id: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"vivosun_growhub_{device_id}_seed_low_water"

    @property
    def available(self) -> bool:
        return is_entity_available(self.coordinator, self._device_id)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.coordinator, self._device_id)

    @property
    def is_on(self) -> bool | None:
        return low_water(reported_seed(self.coordinator, self._device_id))

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        return {"water_warning_code": reported_seed(self.coordinator, self._device_id).get("lackWater")}
