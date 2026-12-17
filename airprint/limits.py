"""Validated resource budgets shared by transport, decoding, and logging."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass


class ResourceLimitExceeded(ValueError):
    """A job exceeds an explicitly configured resource budget."""


def check_budget(size: int, maximum: int, resource: str) -> None:
    if size > maximum:
        raise ResourceLimitExceeded(f"{resource} exceeds the {maximum} byte limit ({size} bytes)")


def _positive_integer(config: Mapping[str, object], name: str, default: int) -> int:
    value = config.get(name, default)
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer; got {value!r}")
    return value


def _socket_timeout(config: Mapping[str, object], default: float) -> float:
    value = config.get("socket_timeout_seconds", default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"socket_timeout_seconds must be a positive finite number; got {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"socket_timeout_seconds must be a positive finite number; got {value!r}")
    return float(value)


@dataclass(frozen=True)
class ResourceLimits:
    max_request_bytes: int = 64 * 1024**2
    max_request_workers: int = 4
    max_raster_bytes: int = 128 * 1024**2
    socket_timeout_seconds: float = 30
    log_max_bytes: int = 5 * 1024**2
    log_backup_count: int = 3
    max_tracked_jobs: int = 1024
    finished_retention_minutes: int = 10

    @classmethod
    def from_config(cls, config: Mapping[str, object]) -> ResourceLimits:
        defaults = cls()
        return cls(
            max_request_bytes=_positive_integer(config, "max_request_bytes", defaults.max_request_bytes),
            max_request_workers=_positive_integer(config, "max_request_workers", defaults.max_request_workers),
            max_raster_bytes=_positive_integer(config, "max_raster_bytes", defaults.max_raster_bytes),
            socket_timeout_seconds=_socket_timeout(config, defaults.socket_timeout_seconds),
            log_max_bytes=_positive_integer(config, "log_max_bytes", defaults.log_max_bytes),
            log_backup_count=_positive_integer(config, "log_backup_count", defaults.log_backup_count),
            max_tracked_jobs=_positive_integer(config, "max_tracked_jobs", defaults.max_tracked_jobs),
            finished_retention_minutes=_positive_integer(
                config, "finished_retention_minutes", defaults.finished_retention_minutes
            ),
        )
