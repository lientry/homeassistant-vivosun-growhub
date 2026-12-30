from __future__ import annotations

import asyncio
import logging
from collections import defaultdict, deque
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from math import ceil
from random import uniform
from time import monotonic, time
from typing import TYPE_CHECKING

from .const import BASE_REST_LIMIT, MAX_REST_LIMIT, MIN_REST_LIMIT
from .exceptions import VivosunApiError, VivosunAuthError, VivosunRateLimitError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)
_WINDOW = 3600
_ACCOUNT_READS = 12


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
        self._requests: deque[tuple[float, str | None, int]] = deque()
        self._strict_limit: int | None = None
        self._demand: dict[str, int] = {}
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
        if limit is None or (type(limit) is int and MIN_REST_LIMIT <= limit <= MAX_REST_LIMIT):
            self._strict_limit = limit

    @property
    def _hourly_demand(self) -> int:
        excess: dict[str, float] = defaultdict(float)
        peak: dict[str, int] = {}
        for _, device, rate in self._requests:
            if device is not None and rate > (current := self._demand.get(device, 0)):
                excess[device] += (rate - current) / rate
                peak[device] = max(peak.get(device, 0), rate)
        retired = sum(min(ceil(extra), peak[device] - self._demand.get(device, 0))
                      for device, extra in excess.items())
        return _ACCOUNT_READS + sum(self._demand.values()) + retired

    @property
    def limit(self) -> int:
        return self._strict_limit or min(MAX_REST_LIMIT, max(BASE_REST_LIMIT, self._hourly_demand))

    def set_fallback_demand(self, hourly_reads: dict[str, int]) -> None:
        self._demand = hourly_reads

    def poll_delay(self) -> float:
        now = monotonic()
        remaining = self._remaining(now)
        if not self._requests or self._hourly_demand <= self.limit:
            return 0
        free = max(1, remaining - 4)
        return max((stamp + _WINDOW - now) / (free + i) for i, (stamp, _, _) in enumerate(self._requests))

    @property
    def remaining(self) -> int:
        return self._remaining(monotonic())

    def _remaining(self, now: float) -> int:
        cutoff = now - _WINDOW
        while self._requests and self._requests[0][0] <= cutoff:
            self._requests.popleft()
        return max(0, self.limit - len(self._requests))

    @property
    def retry_after(self) -> float:
        now = monotonic()
        deadline = self._deadline
        if not self._remaining(now):
            deadline = max(deadline, self._requests[-self.limit][0] + _WINDOW)
        return max(0.0, deadline - now)

    def snapshot(self) -> dict[str, float]:
        remaining = self.remaining
        return {"used": len(self._requests), "limit": self.limit, "remaining": remaining,
                "retry_after": self.retry_after}

    def _defer(self, header: str | None) -> None:
        delay = _retry_seconds(header)
        if delay <= 0:
            delay = min(3600, 60 * 2 ** min(self._failures, 6)) * uniform(0.75, 1)
        self._deadline = max(self._deadline, monotonic() + delay)
        if not self._failures:
            _LOGGER.warning("Pausing Vivosun REST requests for %.0f seconds after throttling or login failure", delay)
        self._failures += 1

    @contextmanager
    def request(self, *, login: bool, point_device: str | None = None) -> Iterator[None]:
        if self._probing or self.retry_after > 0 or (self._setup and self._setup is not asyncio.current_task()):
            raise VivosunRateLimitError("Vivosun account request deferred")
        rate = self._demand.get(point_device, 0) if point_device is not None else 0
        self._requests.append((monotonic(), point_device, rate))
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
