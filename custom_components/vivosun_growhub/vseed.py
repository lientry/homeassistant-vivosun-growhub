"""VSeed S40 reported state and restricted native command mappings."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from .reports import Path, ReportStamp, SparseReports

STAGES = ("Standby", "Germination", "Rooting", "Seedling")
POINT_LOG_KEYS = ("rTemp", "hTemp", "pTemp", "pHumi", "pVpd", "rssi")
SETTING_LIMITS: dict[str, tuple[int, int, int]] = {
    "tTemp": (2000, 3200, 10),
    "tHumi": (100, 9900, 100),
    "lgtLv": (25, 100, 1),
    "lgtOnDur": (0, 86400, 1),
    "lgtEn": (0, 1, 1),
    "pumpEn": (0, 1, 1),
    "pumpMode": (1, 2, 1),
    "pumpOnTime": (0, 86399, 1),
    "pumpDailyRuns": (1, 4, 1),
}

PUMP_MODES: dict[int, str] = {1: "Light-Dependent", 2: "Custom Schedule"}
_POINT_LOG_RANGES: dict[str, tuple[int, int]] = {
    "rTemp": (-5000, 10000),
    "hTemp": (-5000, 10000),
    "pTemp": (-5000, 10000),
    "pHumi": (0, 10000),
    "pVpd": (0, 2000),
    "rssi": (-150, 0),
}


_REPORT_RANGES = {
    "heaterLv": (0, 100),
    "wtpumpLv": (0, 100),
    "pumpEn": (0, 1),
    "pumpDailyRuns": (1, 4),
}


@dataclass
class SeedReports(SparseReports):
    stage: ReportStamp | None = None

    def _merge(self, path: Path, value: object, meta: object, version: int | None, topic: str) -> None:
        if not path and isinstance(value, dict) and "state" in value:
            state_meta = meta.get("state") if isinstance(meta, dict) else None
            self._merge(("state",), value["state"], state_meta, version, topic)
            value = dict(value)
            if value.pop("state") != self.values.get(("state",)):
                value.pop("curParams", None)
        if (path and (bounds := _REPORT_RANGES.get(path[-1]))
                and (type(value) is not int or not bounds[0] <= value <= bounds[1])):
            value = None
        super()._merge(path, value, meta, version, topic)

    def _before_stage(self, stamp: ReportStamp) -> bool:
        if self.stage is None:
            return False
        if (self.stage.timestamp is not None and stamp.timestamp is not None
                and stamp.timestamp != self.stage.timestamp):
            return stamp.timestamp < self.stage.timestamp
        if self.stage.version is not None:
            return stamp.version is None or stamp.version < self.stage.version
        return self.stage.timestamp is not None and stamp.timestamp is None and stamp.version is None

    def accept(self, path: Path, value: object, stamp: ReportStamp) -> bool:
        if path[:1] == ("curParams",):
            return not self._before_stage(stamp)
        if path != ("state",):
            return True
        prior_time = self.stage.timestamp if self.stage else None
        if self.values.get(path) == value and stamp.timestamp in (None, prior_time):
            return True
        self.stage = stamp
        for key in tuple(self.values):
            prior = self.stamps[key]
            unordered = stamp.version is None and prior.version is None and (
                stamp.timestamp is None or prior.timestamp is None
            )
            if key[0] == "curParams" and (self._before_stage(prior) or unordered):
                del self.values[key]
        return True


def parse_point_log(rows: list[object], *, now: int) -> dict[str, int | None]:
    """Return a complete S40 poll, with missing readings explicitly invalidated."""
    valid_rows: list[tuple[int, Mapping[str, object]]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        timestamp = row.get("time")
        try:
            timestamp_number = float(timestamp)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(timestamp_number) or not max(1, now - 300) <= timestamp_number <= now:
            continue
        valid_rows.append((int(timestamp_number), row))
    values: dict[str, int | None] = dict.fromkeys(POINT_LOG_KEYS)
    if not valid_rows:
        return values
    stamp, latest = max(valid_rows, key=lambda item: item[0])
    for key, (minimum, maximum) in _POINT_LOG_RANGES.items():
        raw = latest.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            continue
        try:
            number = float(raw)
        except (ValueError, OverflowError):
            continue
        if number == -6666 or not math.isfinite(number) or not minimum <= number <= maximum:
            continue
        if number.is_integer():
            values[key] = int(number)
    values["sample_time"] = stamp
    return values


def stage_name(state: int) -> str | None:
    """Map confirmed application stage codes without inferring active hardware."""
    return STAGES[state] if type(state) is int and 0 <= state < len(STAGES) else None


def pump_mode_name(raw: object) -> str | None:
    """Map the firmware pumpMode code to the app's irrigation mode label."""
    return PUMP_MODES.get(raw) if type(raw) is int else None


def pump_running(seed: Mapping[str, object]) -> bool | None:
    """Live water pump state from reported wtpumpLv, whatever the reason the pump runs.

    Captured: 0 idle and 100 running, both for irrigation (Quick Irrigation, scheduled runs) and for
    circulation while the heater runs (15 s on every minute), so a running pump does not mean irrigating.
    """
    level = seed.get("wtpumpLv")
    return level > 0 if type(level) is int and 0 <= level <= 100 else None


def heating_circulation(seed: Mapping[str, object]) -> bool | None:
    """Whether the pump runs while the heater heats, when circulation pulses happen (captured while heaterLv > 0).

    It reports overlap, not cause: an irrigation run during heating reads true as well.
    """
    running = pump_running(seed)
    heater = seed.get("heaterLv")
    if running is None or type(heater) is not int or heater < 0:
        return None
    return running and heater > 0


def low_water(seed: Mapping[str, object]) -> bool | None:
    """Reported lackWater (captured: set when a pump run finds the tank empty, reset when the next run starts)."""
    raw = seed.get("lackWater")
    return raw > 0 if type(raw) is int and raw >= 0 else None


def reported_seed(coordinator: object, device_id: str) -> Mapping[str, object]:
    """Read only the reported seed subtree, never a desired acknowledgement."""
    from .entity_helpers import shadow_slice

    seed = shadow_slice(coordinator, device_id, "reported_supported").get("seed")  # type: ignore[arg-type]
    return seed if isinstance(seed, Mapping) else {}


def command(path: tuple[str, ...], value: int) -> dict[str, object]:
    """Build a single allowlisted VSSBS40 desired update, without retries."""
    if type(value) is not int:
        raise ValueError("VSeed settings require integer protocol values")
    if path == ("state",):
        if not 0 <= value <= 3:
            raise ValueError("Unsupported VSeed stage")
        seed: dict[str, object] = {"state": value}
    elif path == ("quickAct", "waterTime"):
        if value not in (0, 600):
            raise ValueError("Quick Irrigation only supports 600 seconds or stop")
        seed = {"quickAct": {"waterTime": value}}
    elif len(path) == 2 and path[0] in ("stage1", "stage2", "stage3") and path[1] in SETTING_LIMITS:
        low, high, step = SETTING_LIMITS[path[1]]
        if not low <= value <= high or value % step:
            raise ValueError("VSeed setting out of supported range")
        seed = {path[0]: {path[1]: value}}
    else:
        raise ValueError("Unsupported VSeed command path")
    return {"state": {"desired": {"seed": seed}}}
