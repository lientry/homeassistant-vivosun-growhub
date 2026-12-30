from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

Path = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReportStamp:
    version: int | None
    timestamp: int | None


def is_fresh(
    previous: ReportStamp | None, incoming: ReportStamp, topic: str,
    *, version_breaks_timestamp_ties: bool = False,
) -> bool:
    if previous is None:
        return True
    if previous.version is not None and (incoming.version is None or incoming.version < previous.version):
        return False
    if previous.timestamp is not None and incoming.timestamp is not None:
        if incoming.timestamp < previous.timestamp:
            return False
        if incoming.timestamp == previous.timestamp and topic.endswith("/get/accepted") and not (
            version_breaks_timestamp_ties and previous.version is not None
            and incoming.version is not None and incoming.version > previous.version
        ):
            return False
    if (
        previous.version == incoming.version and previous.version is not None
        and (incoming.timestamp is None or (
            previous.timestamp is not None and incoming.timestamp <= previous.timestamp
        ))
    ):
        return False
    return not (previous.timestamp is not None and incoming.timestamp is None and incoming.version is None)


@dataclass(slots=True)
class SparseReports:
    values: dict[Path, object] = field(default_factory=dict)
    stamps: dict[Path, ReportStamp] = field(default_factory=dict)
    _timestamps: dict[Path, int] = field(default_factory=dict)
    updated: bool = False
    minimum_version: int | None = None

    def invalidate(self, version: int | None) -> None:
        self.values.clear()
        self.minimum_version = version
        if version is not None:
            for path, stamp in tuple(self.stamps.items()):
                if stamp.version == version:
                    del self.stamps[path]
                    self._timestamps.pop(path, None)

    def apply(self, changes: object, meta: object, version: int | None, topic: str) -> dict[str, object]:
        self.updated = False
        if self.minimum_version is not None and (version is None or version < self.minimum_version):
            return {}
        self._merge((), changes, meta, version, topic)
        result: dict[str, object] = {}
        for path, value in self.values.items():
            parent = result
            for key in path[:-1]:
                parent = cast("dict[str, object]", parent.setdefault(key, {}))
            parent[path[-1]] = value
        return result

    def _fresh(self, path: Path, stamp: ReportStamp, topic: str) -> bool:
        previous = self.stamps.get(path)
        if previous is not None and previous.timestamp is None:
            previous = ReportStamp(previous.version, self._timestamps.get(path))
        return is_fresh(previous, stamp, topic, version_breaks_timestamp_ties=True)

    def _merge(self, path: Path, value: object, meta: object, version: int | None, topic: str) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                child_meta = meta.get(key) if isinstance(meta, dict) else None
                self._merge((*path, key), child, child_meta, version, topic)
            return
        raw = meta.get("timestamp") if isinstance(meta, dict) else None
        stamp = ReportStamp(version, raw if type(raw) is int and raw >= 0 else None)
        for i in range(len(path) + 1):
            if not self._fresh(path[:i], stamp, topic):
                return
        descendants = [key for key in self.stamps if key != path and key[:len(path)] == path]
        removable = [key for key in descendants if self._fresh(key, stamp, topic)]
        if value is not None and len(removable) != len(descendants):
            return
        if not self.accept(path, value, stamp):
            return
        self.updated = True
        self.stamps[path] = stamp
        if stamp.timestamp is not None:
            self._timestamps[path] = stamp.timestamp
        for i in range(1, len(path)):
            self.values.pop(path[:i], None)
        for key in removable:
            self.values.pop(key, None)
        if value is None:
            self.values.pop(path, None)
        elif path:
            self.values[path] = value

    def accept(self, path: Path, value: object, stamp: ReportStamp) -> bool:
        return True
