from __future__ import annotations

import asyncio
import logging
from collections import deque
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from random import uniform
from time import monotonic, time
from typing import TYPE_CHECKING

from .const import DEFAULT_REST_LIMIT, MIN_REST_LIMIT
from .exceptions import VivosunApiError, VivosunAuthError, VivosunRateLimitError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_WINDOW = 3600


def account_budget(hass: HomeAssistant, email: str) -> RequestBudget:
    accounts: dict[str, RequestBudget] = hass.data.setdefault("vivosun_growhub_budgets", {})
    return accounts.setdefault(email.strip().casefold(), RequestBudget())


def _retry_seconds(header: str | None) -> float:
    if not header:
        return 0
    try:
        if header.strip().isdecimal():
            return float(int(header))
        return parsedate_to_datetime(header).timestamp() - time()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


class RequestBudget:
    def __init__(self) -> None:
        self._requests: deque[float] = deque()
        self.limit = DEFAULT_REST_LIMIT
        self._deadline = 0.0
        self._failures = 0
        self._probing = False
        self._setup: asyncio.Task[object] | None = None
        self._plan_events: deque[float] = deque(maxlen=2)

    @contextmanager
    def bootstrap(self, size: int) -> Iterator[None]:
        if self._setup or self.remaining < size or self.retry_after or self._probing:
            raise VivosunRateLimitError("Waiting for Vivosun setup capacity")
        self._setup = asyncio.current_task()
        try:
            yield
        finally:
            self._setup = None

    def admit_plan_event(self) -> bool:
        now = monotonic()
        if self.retry_after or (len(self._plan_events) == 2 and now - self._plan_events[0] < _WINDOW / 2):
            return False
        self._plan_events.append(now)
        return True

    def configure(self, limit: object) -> None:
        if type(limit) is int and MIN_REST_LIMIT <= limit <= DEFAULT_REST_LIMIT:
            self.limit = limit

    @property
    def remaining(self) -> int:
        return self._remaining(monotonic())

    def _remaining(self, now: float) -> int:
        cutoff = now - _WINDOW
        while self._requests and self._requests[0] <= cutoff:
            self._requests.popleft()
        return max(0, self.limit - len(self._requests))

    def poll_delay(self) -> float:
        now = monotonic()
        remaining = self._remaining(now)
        if not self._requests:
            return 0
        free = max(1, remaining - 6)
        return max((stamp + _WINDOW - now) / (free + i) for i, stamp in enumerate(self._requests))

    @property
    def retry_after(self) -> float:
        now = monotonic()
        deadline = self._deadline
        if not self._remaining(now):
            deadline = max(deadline, self._requests[-self.limit] + _WINDOW)
        return max(0.0, deadline - now)

    def snapshot(self) -> dict[str, float]:
        remaining = self.remaining
        return {"used": len(self._requests), "remaining": remaining, "retry_after": self.retry_after}

    def _defer(self, header: str | None) -> None:
        delay = _retry_seconds(header)
        if delay <= 0:
            delay = min(3600, 60 * 2 ** min(self._failures, 6)) * uniform(0.75, 1)
        self._deadline = max(self._deadline, monotonic() + delay)
        if not self._failures:
            _LOGGER.warning("Pausing Vivosun REST requests for %.0f seconds after throttling or login failure", delay)
        self._failures += 1

    @contextmanager
    def request(self, *, login: bool) -> Iterator[None]:
        if self._probing or self.retry_after > 0 or (self._setup and self._setup is not asyncio.current_task()):
            raise VivosunRateLimitError("Vivosun account request deferred")
        self._requests.append(monotonic())
        probe = self._failures > 0
        self._probing = probe
        failures = self._failures
        try:
            yield
        except VivosunRateLimitError as err:
            self._defer(err.retry_header)
            raise
        except VivosunApiError as err:
            if login or (probe and not isinstance(err, VivosunAuthError)):
                self._defer(None)
            raise
        else:
            if probe and failures == self._failures:
                _LOGGER.info("Vivosun REST requests resumed")
                self._failures = 0
                self._deadline = 0
        finally:
            if probe:
                self._probing = False
