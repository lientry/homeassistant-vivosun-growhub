"""Shared physical-port shadow reads and manual power writes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .devices import MODEL_A10, MODEL_A22, MODEL_VGROW

PHYSICAL_PORTS = frozenset({"usb1", "usb2", "plug1", "plug2"})
A10_PORTS = ("plug1",)
A22_PORTS = ("usb1", "usb2", "plug1", "plug2")
VGROW_PORTS = ("usb1", "usb2")
PORTS_BY_MODEL = {MODEL_A10: A10_PORTS, MODEL_A22: A22_PORTS, MODEL_VGROW: VGROW_PORTS}

E42AP_CONFIGURED_PORTS = {
    "sgsaDev": "Port A Device",
    "sgsbDev": "Port B Device",
    "sgscDev": "Port C Device",
    "sgsdDev": "Port D Device",
    "sgseDev": "Port E Device",
    "sgslDev": "Light Port Device",
}
E42AP_CONFIGURED_DEVICES = {0: "Not Connected", 2: "Light", 5: "Duct Fan", 11: "Circulation Fan"}
E25_CONFIGURED_DEVICES = {
    0: "Not Connected", 2: "Light", 4: "Circulation Fan", 5: "Duct Fan", 11: "Circulation Fan", 12: "Light",
}


def configured_port_device(value: object, devices: Mapping[int, str]) -> str | None:
    if type(value) is not int:
        return None
    return devices.get(value, f"Unknown ({value})")


@dataclass(frozen=True)
class PortReport:
    """Actual output and observed metadata, independent of manual write eligibility."""

    is_on: bool | None
    mode: int | None
    in_plan: int | None
    accessory_code: int | None
    can_write: bool


def reported_port(raw: object) -> PortReport:
    """Read the actual reported output level, even during automatic modes or plans."""
    if not isinstance(raw, Mapping):
        return PortReport(None, None, None, None, False)
    mode = raw.get("mode")
    mode = mode if type(mode) is int else None
    in_plan = raw.get("inPlan")
    in_plan = in_plan if type(in_plan) is int else None
    dev = raw.get("dev")
    dev = dev if type(dev) is int else None
    lv = raw.get("lv")
    is_on = bool(lv) if type(lv) is int and lv in (0, 100) else None
    can_write = mode == 0 and in_plan == 0
    return PortReport(is_on, mode, in_plan, dev, can_write)


def build_manual_port_payload(port: str, on: bool) -> dict[str, object]:
    """Request captured manual power level without modifying mode or accessory."""
    if port not in PHYSICAL_PORTS:
        raise ValueError(f"Unknown physical port: {port}")
    return {"state": {"desired": {port: {"manu": {"lv": 100 if on else 0}}}}}
