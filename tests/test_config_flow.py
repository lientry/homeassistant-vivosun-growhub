"""Tests for Vivosun config flow credential validation."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.components import stream
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.vivosun_growhub.const import CONF_CAMERA_IPS, DOMAIN
from custom_components.vivosun_growhub.exceptions import (
    VivosunAuthError,
    VivosunConnectionError,
    VivosunResponseError,
)
from custom_components.vivosun_growhub.models import AuthTokens


def _tokens(*, user_id: str = "user-1") -> AuthTokens:
    return AuthTokens(
        access_token="access-token",
        login_token="login-token",
        refresh_token="refresh-token",
        user_id=user_id,
    )


async def test_config_flow_user_success_creates_entry(hass: object, enable_custom_integrations: None) -> None:
    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = []

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        assert init_result["type"] is FlowResultType.FORM
        assert init_result["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "user@example.com"
        assert result["data"] == {"email": "user@example.com", "password": "secret", "has_camera": False}
        await hass.async_block_till_done()


async def test_config_flow_user_with_camera_shows_optional_camera_step(
    hass: object, enable_custom_integrations: None
) -> None:
    from custom_components.vivosun_growhub.models import DeviceInfo

    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = [
            DeviceInfo(
                device_id="camera-1",
                model='',
                mqtt_route=None,
                name="GrowCam C4",
                online=True,
                scene_id=1001,
                device_type="camera",
            )
        ]

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "camera"


async def test_config_flow_camera_step_can_store_optional_ip(hass: object, enable_custom_integrations: None) -> None:
    from custom_components.vivosun_growhub.models import DeviceInfo

    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = [
            DeviceInfo(
                device_id="camera-1",
                model='',
                mqtt_route=None,
                name="GrowCam C4",
                online=True,
                scene_id=1001,
                device_type="camera",
            )
        ]

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        camera_result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )
        result = await hass.config_entries.flow.async_configure(
            camera_result["flow_id"],
            user_input={"camera_ip": "10.0.15.202"},
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["data"] == {"email": "user@example.com", "password": "secret", "has_camera": True}
        assert result["options"] == {CONF_CAMERA_IPS: {"camera-1": "10.0.15.202"}}


async def test_config_flow_camera_step_configures_each_discovered_camera(
    hass: object, enable_custom_integrations: None
) -> None:
    from custom_components.vivosun_growhub.models import DeviceInfo

    cameras = [
        DeviceInfo(
            device_id=f"camera-{index}",
            model='',
            mqtt_route=None,
            name=f"GrowCam Tent {index}",
            online=True,
            scene_id=1000 + index,
            device_type="camera",
            camera_username=f"cam{index}",
            camera_password="a@b",
        )
        for index in (1, 2)
    ]
    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = cameras
        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        first_camera = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )
        with patch.object(stream, "async_check_stream_client_error") as check:
            check.side_effect = stream.StreamOpenClientError("private detail", stream.StreamClientError.Unauthorized)
            retry = await hass.config_entries.flow.async_configure(
                first_camera["flow_id"], user_input={"camera_ip": "10.0.15.203", "test_connection": True},
            )
            assert retry["errors"] == {"camera_ip": "camera_rejected"}
            assert retry["description_placeholders"]["camera_name"] == "GrowCam Tent 1"
            assert retry["data_schema"]({}) == {"camera_ip": "10.0.15.203", "test_connection": True}
            check.assert_awaited_once_with(hass, "rtsp://cam1:a%40b@10.0.15.203:554/")
            check.side_effect = None
            second_camera = await hass.config_entries.flow.async_configure(
                retry["flow_id"], user_input={"camera_ip": "10.0.15.202", "test_connection": True},
            )
            assert second_camera["data_schema"]({})["test_connection"] is False
            check.assert_awaited_with(hass, "rtsp://cam1:a%40b@10.0.15.202:554/")
        assert second_camera["type"] is FlowResultType.FORM
        assert second_camera["description_placeholders"]["camera_name"] == "GrowCam Tent 2"

        result = await hass.config_entries.flow.async_configure(
            second_camera["flow_id"],
            user_input={"camera_ip": "10.0.15.203"},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {
        CONF_CAMERA_IPS: {
            "camera-1": "10.0.15.202",
            "camera-2": "10.0.15.203",
        }
    }


async def test_config_flow_camera_step_rejects_invalid_ip(hass: object, enable_custom_integrations: None) -> None:
    from custom_components.vivosun_growhub.models import DeviceInfo

    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = [
            DeviceInfo(
                device_id="camera-1",
                model='',
                mqtt_route=None,
                name="GrowCam C4",
                online=True,
                scene_id=1001,
                device_type="camera",
            )
        ]

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        camera_result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )
        result = await hass.config_entries.flow.async_configure(
            camera_result["flow_id"],
            user_input={"camera_ip": "not-an-ip"},
        )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "camera"
        assert result["errors"] == {"camera_ip": "invalid_ip"}


async def test_config_flow_user_invalid_auth_maps_error(hass: object, enable_custom_integrations: None) -> None:
    with patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login:
        login.side_effect = VivosunAuthError("bad credentials")

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "bad"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}


async def test_config_flow_user_cannot_connect_maps_error(hass: object, enable_custom_integrations: None) -> None:
    with patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login:
        login.side_effect = VivosunConnectionError("offline")

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


async def test_config_flow_user_response_error_maps_unknown(hass: object, enable_custom_integrations: None) -> None:
    with patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login:
        login.side_effect = VivosunResponseError("unexpected payload")

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "unknown"}


async def test_config_flow_user_unexpected_error_maps_unknown(hass: object, enable_custom_integrations: None) -> None:
    with patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login:
        login.side_effect = RuntimeError("boom")

        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "unknown"}


async def test_config_flow_duplicate_user_id_aborts(hass: object, enable_custom_integrations: None) -> None:
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="account-123",
        data={"email": "existing@example.com", "password": "secret"},
    )
    existing.add_to_hass(hass)

    with (
        patch("custom_components.vivosun_growhub.config_flow.VivosunApiClient.login", new_callable=AsyncMock) as login,
        patch(
            "custom_components.vivosun_growhub.config_flow.VivosunApiClient.get_devices",
            new_callable=AsyncMock,
        ) as get_devices,
        patch("custom_components.vivosun_growhub.async_setup_entry", return_value=True),
        patch("custom_components.vivosun_growhub.async_setup", return_value=True),
    ):
        login.return_value = _tokens(user_id="account-123")
        get_devices.return_value = []
        init_result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            init_result["flow_id"],
            user_input={"email": "user@example.com", "password": "secret"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
