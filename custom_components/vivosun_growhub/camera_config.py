"""Shared GrowCam configuration helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from ipaddress import ip_address
from typing import TYPE_CHECKING
from urllib.parse import quote

from homeassistant.components import stream
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_CAMERA_IP, CONF_CAMERA_IPS

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .models import DeviceInfo


def camera_source(camera: DeviceInfo, address: str) -> str | None:
    if not camera.camera_username or not camera.camera_password:
        return None
    username = quote(camera.camera_username, safe="")
    password = quote(camera.camera_password, safe="")
    host = f"[{address}]" if ":" in address else address
    return f"rtsp://{username}:{password}@{host}:554/"


async def camera_ip_error(hass: HomeAssistant, camera: DeviceInfo, address: str, *, test: bool) -> str | None:
    if not address:
        return None
    if "%" in address:
        return "invalid_ip"
    try:
        ip = ip_address(address)
    except ValueError:
        return "invalid_ip"
    if not test:
        return None
    if not ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_reserved:
        return "camera_lan_only"
    source = camera_source(camera, address)
    if source is None:
        return "camera_missing_login"
    try:
        async with asyncio.timeout(12):
            await stream.async_check_stream_client_error(hass, source)
    except stream.StreamOpenClientError as err:
        if err.error_code in (stream.StreamClientError.Unauthorized, stream.StreamClientError.Forbidden):
            return "camera_rejected"
        return "camera_unreachable"
    except OSError:
        return "camera_unreachable"
    except (HomeAssistantError, ImportError):
        return "camera_test_unavailable"
    return None


def camera_ips_from_options(
    options: Mapping[str, object],
    camera_devices: Sequence[DeviceInfo],
) -> dict[str, str]:
    """Return configured camera IPs, including the legacy single-camera option."""
    camera_ips: dict[str, str] = {}
    configured = options.get(CONF_CAMERA_IPS)
    if isinstance(configured, Mapping):
        for device_id, value in configured.items():
            if isinstance(device_id, str) and isinstance(value, str) and value.strip():
                camera_ips[device_id] = value.strip()

    legacy_ip = options.get(CONF_CAMERA_IP)
    if camera_devices and isinstance(legacy_ip, str) and legacy_ip.strip():
        camera_ips.setdefault(camera_devices[0].device_id, legacy_ip.strip())
    return camera_ips
