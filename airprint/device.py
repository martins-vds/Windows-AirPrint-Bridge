"""Read-only Windows capabilities and live queue status used by IPP."""

from __future__ import annotations

from dataclasses import dataclass

import win32con
import win32print

from .ipp import IPP_MEDIA_SIZES
from .printers import _paper_sizes_match, printer_handle
from .settings import logger


@dataclass(frozen=True)
class PrinterProfile:
    color: bool
    media: dict[str, tuple[float, float]]
    default_media: str
    state: int
    reasons: tuple[str, ...]
    queued: int
    accepting: bool


_PRINTER_ERRORS = (
    (0x01, "paused"),
    (0x04, "shutdown"),
    (0x08, "media-jam-error"),
    (0x10, "media-empty-error"),
    (0x80, "connecting-to-device-error"),
    (0x800, "output-area-full-error"),
    (0x1000, "other-error"),
    (0x40000, "toner-empty-error"),
    (0x400000, "door-open-error"),
    (0x2000000, "connecting-to-device-error"),
)


def _printer_reasons(flags: int) -> tuple[str, ...]:
    return tuple(dict.fromkeys(reason for flag, reason in _PRINTER_ERRORS if flags & flag))


def _printer_state(flags: int, queued: int) -> tuple[int, tuple[str, ...]]:
    reasons = _printer_reasons(flags)
    if reasons:
        return 5, reasons
    if flags & (0x02 | 0x100000 | 0x200000):
        return 5, ("other-error",)
    if flags & (0x200 | 0x400 | 0x4000) or queued:
        return 4, ("none",)
    return 3, ("none",)


def _paper_values(printer: str, capability: int, description: str) -> list:
    values = win32print.DeviceCapabilities(printer, "", capability)
    if not isinstance(values, (tuple, list)):
        raise OSError(f"Windows did not provide printer {description}")
    if not values:
        raise OSError(f"The driver reports no {description}")
    return list(values)


def _media_name(dimensions: tuple[float, float]) -> str:
    return next(
        (name for name, known in IPP_MEDIA_SIZES.items() if _paper_sizes_match(dimensions, known, tolerance_mm=0.1)),
        f"custom_win32_{dimensions[0]:g}x{dimensions[1]:g}mm",
    )


def _media(printer: str, devmode) -> tuple[dict[str, tuple[float, float]], str | None]:
    media = {}
    default = None
    identifiers = _paper_values(printer, win32con.DC_PAPERS, "paper identifiers")
    sizes = _paper_values(printer, win32con.DC_PAPERSIZE, "paper sizes")
    for identifier, size in zip(identifiers, sizes, strict=True):
        dimensions = size["x"] / 10.0, size["y"] / 10.0
        if min(dimensions) <= 0:
            raise OSError("Windows reported nonpositive printer paper dimensions")
        keyword = _media_name(dimensions)
        media[keyword] = dimensions
        if identifier == getattr(devmode, "PaperSize", None):
            default = keyword
    return media, default


def printer_profile(printer: str) -> PrinterProfile:
    with printer_handle(printer) as handle:
        properties = win32print.GetPrinter(handle, 2)
    color = win32print.DeviceCapabilities(printer, "", win32con.DC_COLORDEVICE)
    if color < 0:
        raise OSError("Windows did not provide printer color capabilities")
    media, default = _media(printer, properties["pDevMode"])
    if default is None:
        default = next(iter(media))
        logger.warning("Driver default media was not identified; using %s", default)
    queued = properties["cJobs"]
    state, reasons = _printer_state(properties["Status"], queued)
    return PrinterProfile(bool(color), media, default, state, reasons, queued, not bool(properties["Status"] & 0x04))
