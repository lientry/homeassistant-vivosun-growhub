"""Data models for the Vivosun GrowHub integration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .devices import STATE_HEATER_MODELS

if TYPE_CHECKING:
    from .coordinator import VivosunCoordinator


@dataclass(slots=True)
class RuntimeData:
    """Runtime data container for a config entry."""

    entry_id: str
    coordinator: VivosunCoordinator | None = None
    devices: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True, eq=False)
class Firmware:
    shadow_version: int
    installed: str
    latest: str | None = None
    url: str | None = None


@dataclass(slots=True, frozen=True)
class FirmwareOffer:
    version: str
    url: str | None


@dataclass(slots=True, frozen=True)
class MqttRoute:
    thing: str
    channel_prefix: str


@dataclass(slots=True, frozen=True)
class AuthTokens:
    """Authentication tokens returned by the Vivosun login endpoint."""

    access_token: str
    login_token: str
    refresh_token: str
    user_id: str


@dataclass(slots=True, frozen=True)
class DeviceInfo:
    """Device entry parsed from getTotalList endpoint."""

    device_id: str
    model: str
    mqtt_route: MqttRoute | None
    name: str
    online: bool
    scene_id: int
    device_type: str = "unknown"
    camera_username: str | None = None
    camera_password: str | None = None
    supports_point_log: bool = True
    device_group_id: int | None = None

    @property
    def model_token(self) -> str:
        return self.model.upper()

    @property
    def heater_uses_state_power(self) -> bool:
        return self.model_token in STATE_HEATER_MODELS


@dataclass(slots=True, frozen=True)
class CaptureDevice:
    """Account-discovered routing for read-only capture, independent of entities."""

    client_id: str
    device_id: str
    topic_prefix: str
    name: str
    device_type: str
    missing_fields: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class PlanStageInfo:
    """Plan stage details fetched from iot/plan/stageInfo."""

    stage_name: str
    icon: str
    content: dict[str, object]


@dataclass(slots=True, frozen=True)
class AwsIdentity:
    """AWS IoT identity payload parsed from awsIdentity endpoint."""

    aws_host: str
    aws_region: str
    aws_identity_id: str
    aws_open_id_token: str
    aws_port: int
