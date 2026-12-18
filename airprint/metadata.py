"""Truthful configured printer descriptions and observed status timestamps."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping

from .device import PrinterProfile
from .ipp import _encode_attribute, _encode_date_time, _encode_integer_attribute, _encode_text_attribute
from .network import uri_authority
from .settings import IPP_PORT, load_config
from .tracking import JobRegistry

_STARTED_AT = time.time()


def _text(config: Mapping[str, object], key: str) -> str:
    value = config.get(key, "")
    if not isinstance(value, str) or len(value.encode("utf-8")) > 127:
        raise ValueError(f"{key} must contain at most 127 UTF-8 bytes")
    return value


def _geo(config: Mapping[str, object]) -> bytes:
    value = _text(config, "printer_geo_location")
    if not value:
        return _encode_attribute(0x12, "printer-geo-location", b"")
    match = re.fullmatch(r"geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)(?:,-?\d+(?:\.\d+)?)?(?:;u=\d+(?:\.\d+)?)?", value)
    if match is None:
        raise ValueError("printer_geo_location must be a geo: latitude,longitude URI")
    if abs(float(match[1])) > 90 or abs(float(match[2])) > 180:
        raise ValueError("printer_geo_location has invalid latitude or longitude")
    return _encode_text_attribute(0x45, "printer-geo-location", value)


def _rate(config: Mapping[str, object], name: str, driver_rate: int | None) -> bytes:
    value = config.get(name.replace("-", "_"))
    if value is None:
        value = driver_rate
    if value is None:
        return _encode_attribute(0x12, name, b"")
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise ValueError(f"{name} must be an integer from 0 to 2147483647, or null")
    return _encode_integer_attribute(name, value)


def descriptions(host: str, port: int = IPP_PORT) -> bytes:
    config = load_config()
    return b"".join(
        (
            _geo(config),
            _encode_text_attribute(0x41, "printer-organization", _text(config, "printer_organization")),
            _encode_text_attribute(0x41, "printer-organizational-unit", _text(config, "printer_organizational_unit")),
            _encode_text_attribute(0x45, "printer-icons", f"http://{uri_authority(host, port)}/icon.png"),
            _encode_text_attribute(0x44, "printer-get-attributes-supported", "document-format"),
        )
    )


def print_rates(profile: PrinterProfile) -> bytes:
    config = load_config()
    result = _rate(config, "pages-per-minute", profile.pages_per_minute)
    if profile.color:
        result += _rate(config, "pages-per-minute-color", profile.pages_per_minute_color)
    return result


def status_times(profile: PrinterProfile, configuration: bytes, state: bytes, jobs: JobRegistry | None) -> bytes:
    now, configured, changed = time.time(), _STARTED_AT, _STARTED_AT
    origin = _STARTED_AT
    if jobs is not None:
        now, configured, changed = jobs.observe_printer(profile.printer, configuration, state)
        origin = jobs.origin
    parts = [
        _encode_integer_attribute("printer-up-time", max(1, min(2**31 - 1, int(now - origin)))),
        _encode_date_time("printer-current-time", now),
    ]
    for name, value in (("config", configured), ("state", changed)):
        parts.extend(
            (
                _encode_integer_attribute(f"printer-{name}-change-time", max(0, min(2**31 - 1, int(value - origin)))),
                _encode_date_time(f"printer-{name}-change-date-time", value),
            )
        )
    return b"".join(parts)
