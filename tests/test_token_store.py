"""Saved tokens replace the login request on restart, with a safe fallback."""

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant

from custom_components.vivosun_growhub.coordinator import VivosunCoordinator
from custom_components.vivosun_growhub.exceptions import VivosunAuthError, VivosunRateLimitError
from custom_components.vivosun_growhub.token_store import TokenStore
from tests.test_coordinator import _ApiStub, _AwsAuthStub, _credentials, _patch_coordinator_deps

EMAIL = "user@example.com"


async def _start(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, api: _ApiStub) -> None:
    aws = _AwsAuthStub()
    aws.queue_credentials(_credentials(datetime.now(tz=UTC) + timedelta(hours=1)))
    _patch_coordinator_deps(monkeypatch, api, aws)
    coordinator = VivosunCoordinator(
        hass, object(), email=EMAIL, password="secret", token_store=TokenStore(hass, "entry", EMAIL),
    )
    try:
        await coordinator._bootstrap_chain()
    finally:
        await coordinator.async_shutdown()


async def test_second_start_skips_login(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _ApiStub(), _ApiStub()
    await _start(hass, monkeypatch, first)
    await _start(hass, monkeypatch, second)
    assert first.calls[:2] == ["login", "get_devices"]
    assert "login" not in second.calls
    saved = await TokenStore(hass, "entry", EMAIL)._store.async_load()
    assert saved is not None
    assert saved["access_token"] == first.tokens.access_token
    assert "secret" not in repr(saved)
    assert EMAIL not in repr(saved)
    assert second.calls[0] == "get_devices"


@pytest.mark.parametrize("request_name", ["get_devices", "get_aws_identity"])
async def test_rejected_tokens_log_in_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, request_name: str,
) -> None:
    await _start(hass, monkeypatch, _ApiStub())
    api = _ApiStub()
    real = getattr(api, request_name)
    seen: list[object] = []

    async def rejected_once(tokens: object) -> object:
        seen.append(tokens)
        if len(seen) == 1:
            raise VivosunAuthError("expired")
        return await real(tokens)

    monkeypatch.setattr(api, request_name, rejected_once)
    await _start(hass, monkeypatch, api)
    assert api.calls.count("login") == 1
    assert len(seen) == 2


async def test_rate_limit_does_not_trigger_login(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    await _start(hass, monkeypatch, _ApiStub())
    api = _ApiStub()

    async def get_devices(_tokens: object) -> object:
        raise VivosunRateLimitError("too fast")

    monkeypatch.setattr(api, "get_devices", get_devices)
    with pytest.raises(VivosunRateLimitError):
        await _start(hass, monkeypatch, api)
    assert "login" not in api.calls


async def test_other_account_damage_and_removal(hass: HomeAssistant) -> None:
    store = TokenStore(hass, "entry", EMAIL)
    assert await store.async_load() is None
    tokens = _ApiStub().tokens
    await store.async_save(tokens)
    assert await TokenStore(hass, "entry", " User@Example.com ").async_load() == tokens
    assert await TokenStore(hass, "entry", "other@example.com").async_load() is None
    await store._store.async_save({"account": store._account, "access_token": ""})
    assert await store.async_load() is None
    await store.async_save(tokens)
    await store.async_remove()
    assert await TokenStore(hass, "entry", EMAIL).async_load() is None
