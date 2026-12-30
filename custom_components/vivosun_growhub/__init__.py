"""The Vivosun GrowHub integration."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import probatio as vol
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    DOMAIN,
    OPTION_REMEMBER_MANUAL_SETTINGS,
    OPTION_REST_LIMIT,
    OPTION_SUPPORT_CAPTURE_ENABLED,
    PLATFORMS,
    SERVICE_START_SUPPORT_CAPTURE,
    SERVICE_STOP_SUPPORT_CAPTURE,
    SUPPORT_CAPTURE_DEFAULT_MAX_EVENTS,
)
from .coordinator import VivosunCoordinator
from .exceptions import VivosunGrowhubError
from .garden_topology import GardenTopology
from .manual_preferences import MANUAL_CHANNELS, ManualPreferences
from .models import RuntimeData
from .token_store import TokenStore

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_RETIRED_PLAN_ROLES = frozenset({
    "plan_stage", "plan_light", "plan_cfan", "plan_dfan", "plan_hmdf",
    "plan_dhmdf", "plan_drip", "plan_heat", "plan_aircd",
})


def retire_controller_plan_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Disable historical controller plan rows without changing identity or user metadata."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    for row in er.async_entries_for_config_entry(registry, entry.entry_id):
        if row.domain != "sensor" or row.platform != DOMAIN or row.device_id is None:
            continue
        device = devices.async_get(row.device_id)
        if device is None or device.config_entry_id != entry.entry_id:
            continue
        for domain, identifier in device.identifiers:
            if domain != DOMAIN or identifier.startswith("garden:"):
                continue
            prefix = f"vivosun_growhub_{identifier}_"
            if row.unique_id.startswith(prefix) and row.unique_id[len(prefix):] in _RETIRED_PLAN_ROLES:
                if row.disabled_by is None:
                    registry.async_update_entity(row.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION)
                break

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant, ServiceCall
    from homeassistant.helpers.typing import ConfigType


def _domain_data(hass: HomeAssistant) -> MutableMapping[str, RuntimeData]:
    """Return typed domain runtime storage."""
    return cast("MutableMapping[str, RuntimeData]", hass.data.setdefault(DOMAIN, {}))


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Vivosun GrowHub integration from yaml (unused)."""
    _ = config
    hass.data.setdefault(DOMAIN, {})
    _register_services(hass)
    return True


def _register_services(hass: HomeAssistant) -> None:
    """Register integration-wide support capture services once."""
    async def _handle_start(call: ServiceCall) -> None:
        await _async_handle_start_support_capture(hass, call)

    async def _handle_stop(call: ServiceCall) -> None:
        await _async_handle_stop_support_capture(hass, call)

    if not hass.services.has_service(DOMAIN, SERVICE_START_SUPPORT_CAPTURE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_START_SUPPORT_CAPTURE,
            _handle_start,
            schema=vol.Schema(
                {
                    vol.Optional("entry_id"): str,
                    vol.Optional("max_events", default=SUPPORT_CAPTURE_DEFAULT_MAX_EVENTS): vol.All(
                        vol.Coerce(int), vol.Range(min=10, max=5000)
                    ),
                }
            ),
        )
    if not hass.services.has_service(DOMAIN, SERVICE_STOP_SUPPORT_CAPTURE):
        hass.services.async_register(
            DOMAIN,
            SERVICE_STOP_SUPPORT_CAPTURE,
            _handle_stop,
            schema=vol.Schema({vol.Optional("entry_id"): str}),
        )


def _resolve_runtime_for_service(hass: HomeAssistant, entry_id: str | None) -> RuntimeData:
    """Resolve a target config entry for support capture services."""
    domain_data = _domain_data(hass)
    if entry_id is not None:
        runtime = domain_data.get(entry_id)
        if runtime is None or runtime.coordinator is None:
            raise ServiceValidationError(f"Unknown or unloaded Vivosun entry_id: {entry_id}")
        return runtime

    runtimes = [runtime for runtime in domain_data.values() if runtime.coordinator is not None]
    if len(runtimes) != 1:
        raise ServiceValidationError("entry_id is required when multiple Vivosun entries are configured")
    return runtimes[0]


async def _async_handle_start_support_capture(hass: HomeAssistant, call: ServiceCall) -> None:
    """Start support capture for a config entry."""
    runtime = _resolve_runtime_for_service(hass, cast("str | None", call.data.get("entry_id")))
    coordinator = runtime.coordinator
    if coordinator is None:
        raise ServiceValidationError("Vivosun coordinator is not loaded")
    await coordinator.async_start_support_capture(
        max_events=cast("int", call.data.get("max_events", SUPPORT_CAPTURE_DEFAULT_MAX_EVENTS))
    )


async def _async_handle_stop_support_capture(hass: HomeAssistant, call: ServiceCall) -> None:
    """Stop support capture for a config entry."""
    runtime = _resolve_runtime_for_service(hass, cast("str | None", call.data.get("entry_id")))
    coordinator = runtime.coordinator
    if coordinator is None:
        raise ServiceValidationError("Vivosun coordinator is not loaded")
    await coordinator.async_stop_support_capture()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Convert the former per-channel selector to the sole Boolean option once."""
    if entry.version != 1:
        return False
    if entry.minor_version >= 2:
        return True

    previous = entry.options.get(OPTION_REMEMBER_MANUAL_SETTINGS, False)
    if type(previous) is bool:
        enabled = previous
    elif isinstance(previous, list):
        enabled = bool(previous) and all(
            isinstance(key, str) and ":" in key and bool(key.rsplit(":", 1)[0])
            and key.rsplit(":", 1)[1] in MANUAL_CHANNELS
            for key in previous
        )
    else:
        enabled = False
    options = dict(entry.options)
    if enabled:
        options[OPTION_REMEMBER_MANUAL_SETTINGS] = True
    else:
        options.pop(OPTION_REMEMBER_MANUAL_SETTINGS, None)
    hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Vivosun GrowHub from a config entry."""
    _register_services(hass)
    retire_controller_plan_entities(hass, entry)
    email_value = entry.data.get(CONF_EMAIL)
    password_value = entry.data.get(CONF_PASSWORD)
    if not isinstance(email_value, str) or not isinstance(password_value, str):
        raise ConfigEntryNotReady("Missing credentials in config entry")

    coordinator = VivosunCoordinator(
        hass,
        async_get_clientsession(hass),
        email=email_value,
        password=password_value,
        rest_limit=entry.options.get(OPTION_REST_LIMIT),
        token_store=TokenStore(hass, entry.entry_id, email_value),
    )

    try:
        await coordinator.async_start()
        coordinator.set_garden_topology(GardenTopology(hass, entry.entry_id))
        preferences = ManualPreferences(
            hass, entry.entry_id, entry.options.get(OPTION_REMEMBER_MANUAL_SETTINGS) is True,
        )
        await preferences.async_load()
        coordinator.manual_preferences = preferences
        if entry.options.get(OPTION_SUPPORT_CAPTURE_ENABLED) is True:
            await coordinator.async_start_support_capture(max_events=SUPPORT_CAPTURE_DEFAULT_MAX_EVENTS)
    except VivosunGrowhubError as err:
        await coordinator.async_shutdown()
        raise ConfigEntryNotReady(str(err)) from err
    except Exception:
        await coordinator.async_shutdown()
        raise

    _domain_data(hass)[entry.entry_id] = RuntimeData(
        entry_id=entry.entry_id,
        coordinator=coordinator,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a Vivosun GrowHub config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False

    domain_data = _domain_data(hass)
    runtime = domain_data.pop(entry.entry_id, None)
    if runtime is not None and runtime.coordinator is not None:
        await runtime.coordinator.async_shutdown()
    if not domain_data:
        hass.services.async_remove(DOMAIN, SERVICE_START_SUPPORT_CAPTURE)
        hass.services.async_remove(DOMAIN, SERVICE_STOP_SUPPORT_CAPTURE)
        hass.data.pop(DOMAIN, None)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete saved tokens when the account is removed."""
    await TokenStore(hass, entry.entry_id, str(entry.data.get(CONF_EMAIL, ""))).async_remove()
