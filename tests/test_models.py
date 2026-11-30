"""Tests for Vivosun device type inference."""

from __future__ import annotations

import pytest

from custom_components.vivosun_growhub.devices import infer_device_type, model_from_client_id


@pytest.mark.parametrize("model", [
    "VSPLUGA10", "VSPLUGA22", "VSCBC80", "VSCTL001", "VSCTL002",
    "VSCTLE42A", "VSCTLE42AP", "VSCTLY18", "VSACA08", "VSHUMH05",
    "VSHUMH09", "VSHUMH19", "VSSBS40", "VSDRYD12", "VSX100", "vsctl002",
])
def test_model_tokens_accepted_in_both_client_id_shapes(model: str) -> None:
    assert model_from_client_id(model) == model
    assert model_from_client_id(f"vivosun-{model}-1") == model


@pytest.mark.parametrize("fragment", ["", "device", "OTHER", "VSCTL", "VS123", "VSCTL_002"])
def test_unproven_model_tokens_rejected_in_both_client_id_shapes(fragment: str) -> None:
    assert model_from_client_id(fragment) == ""
    assert model_from_client_id(f"vivosun-{fragment}-1") == ""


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
