"""Persist Vivosun tokens so a restart or reload does not need a new login."""

from __future__ import annotations

import logging
from hashlib import sha256
from typing import TYPE_CHECKING

from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .models import AuthTokens

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_FIELDS = ("access_token", "login_token", "refresh_token", "user_id")


class TokenStore:
    """Keep one account's tokens in a private Home Assistant storage file."""

    def __init__(self, hass: HomeAssistant, entry_id: str, email: str) -> None:
        self._store: Store[dict[str, str]] = Store(hass, 1, f"{DOMAIN}_tokens_{entry_id}", private=True)
        self._account = sha256(email.strip().casefold().encode()).hexdigest()

    async def async_load(self) -> AuthTokens | None:
        """Return saved tokens for this account, or None to log in normally."""
        try:
            saved = await self._store.async_load()
        except Exception:
            _LOGGER.warning("Cannot load saved Vivosun tokens; logging in", exc_info=True)
            return None
        if not isinstance(saved, dict) or saved.get("account") != self._account:
            return None
        values = {field: saved.get(field) for field in _FIELDS}
        if not all(isinstance(value, str) and value for value in values.values()):
            return None
        return AuthTokens(**{field: str(value) for field, value in values.items()})

    async def async_save(self, tokens: AuthTokens) -> None:
        """Save tokens; a storage failure must not stop the integration."""
        try:
            await self._store.async_save(
                {"account": self._account, **{field: getattr(tokens, field) for field in _FIELDS}}
            )
        except Exception:
            _LOGGER.warning("Cannot save Vivosun tokens", exc_info=True)

    async def async_remove(self) -> None:
        """Delete saved tokens with the config entry."""
        await self._store.async_remove()
