"""Tests for Vivosun device type inference."""

from __future__ import annotations

from custom_components.vivosun_growhub.models import infer_device_type


def test_infer_device_type_prefers_dehumidifier_over_humidifier_substring() -> None:
    assert infer_device_type("Tent dehumidifier", "") == "dehumidifier"


def test_infer_device_type_uses_dehumidifier_model_token() -> None:
    assert infer_device_type("Tent", "VSDRYD12") == "dehumidifier"


def test_infer_device_type_uses_vsctl_controller_model_token() -> None:
    assert infer_device_type("Tent", "VSCTL002") == "controller"


def test_infer_device_type_uses_vscb_curing_box_model_token() -> None:
    assert infer_device_type("Post Harvest", "VSCBC80") == "curing_box"


def test_infer_device_type_recognizes_c08_only() -> None:
    assert infer_device_type("Tent unit", "VSACA08") == "air_conditioner"
    assert infer_device_type("GrowHub AC", "VSACA08") == "air_conditioner"
    assert infer_device_type("Tent unit", "VSACA99") == "unknown"


def test_infer_device_type_air_conditioner_model_token() -> None:
    assert infer_device_type("AeroLush C08", "VSACA08") == "air_conditioner"
