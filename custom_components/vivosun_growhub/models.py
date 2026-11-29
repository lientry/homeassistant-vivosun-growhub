"""Data models for the Vivosun GrowHub integration."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .devices import MODEL_THB1, MODEL_W70, MODEL_W72

if TYPE_CHECKING:
    from .coordinator import VivosunCoordinator


@dataclass(slots=True)
class RuntimeData:
    """Runtime data container for a config entry."""

    entry_id: str
    coordinator: VivosunCoordinator | None = None
    devices: dict[str, object] = field(default_factory=dict)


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
        return self.model_token in (MODEL_W70, MODEL_W72)


def infer_device_type(name: str, model: str = "", *, client_id: str = "") -> str:
    """Infer device type from stable model tokens and friendly-name hints."""
    combined = f"{name} {model} {client_id}".lower()
    model_token = model.upper()
    if model_token == "VSPLUGA10":
        return "a10"
    if model_token == "VSPLUGA22":
        return "a22"
    if model_token == "VSSBS40":
        return "vseed"
    if model_token == "VSACA08":
        return "air_conditioner"
    if model_token == MODEL_THB1:
        return "aerolab"
    if model_token.startswith("VSCTL") or "growhub" in combined or "controller" in combined:
        return "controller"
    if model_token.startswith("VSDRY") or "aerodrain" in combined or "dehumidifier" in combined:
        return "dehumidifier"
    if model_token.startswith(("VSHMD", "VSHUM")) or "aerostream" in combined or "humidifier" in combined:
        return "humidifier"
    if model_token.startswith("VSHT") or "aeroflux" in combined or "heater" in combined:
        return "heater"
    if "growcam" in combined or "camera" in combined:
        return "camera"
    if model_token.startswith("VSCB") or "vcure" in combined:
        return "curing_box"
    return "unknown"


@dataclass(slots=True, frozen=True)
class CaptureDevice:
    """Account-discovered routing for read-only capture, independent of entities."""

    client_id: str
    device_id: str
    topic_prefix: str
    name: str
    device_type: str
    missing_fields: tuple[str, ...] = ()


def model_from_client_id(client_id: str) -> str:
    parts = client_id.split("-")
    candidate = parts[1] if len(parts) >= 2 else client_id
    return candidate if re.fullmatch(r"VS[A-Z]+[0-9][A-Z0-9]*", candidate, re.IGNORECASE) else ""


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
