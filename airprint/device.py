"""Read-only Windows capabilities and live queue status used by IPP."""

from __future__ import annotations

from dataclasses import dataclass

import pywintypes
import win32con
import win32print

from .ipp import IPP_MEDIA_SIZES
from .printers import _paper_sizes_match, printer_handle
from .settings import logger

MEDIA_MARGIN_NAMES = ("media-bottom-margin", "media-left-margin", "media-right-margin", "media-top-margin")


@dataclass(frozen=True)
class PrinterProfile:
    color: bool
    media: dict[str, tuple[float, float]]
    default_media: str
    state: int
    reasons: tuple[str, ...]
    queued: int
    accepting: bool
    resolutions: tuple[tuple[int, int], ...]
    default_resolution: tuple[int, int]
    printer: str
    sources: dict[str, int]
    media_types: dict[str, int]
    pages_per_minute: int | None = None
    pages_per_minute_color: int | None = None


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


def _default_choice(printer: str, capability: int, names: dict[int, str], selected: int, prefix: str) -> dict[str, int]:
    values = _paper_values(printer, capability, prefix)
    chosen = selected if selected in values else values[0]
    if selected not in values:
        logger.warning("Driver default %s was not identified; selecting supported value %s", prefix, chosen)
    return {names.get(chosen, f"win32-{prefix}-{chosen}"): chosen}


def _resolutions(printer: str, devmode) -> tuple[tuple[tuple[int, int], ...], tuple[int, int]]:
    values = tuple(
        (value["xdpi"], value["ydpi"]) for value in _paper_values(printer, win32con.DC_ENUMRESOLUTIONS, "resolutions")
    )
    if any(min(value) <= 0 for value in values):
        raise OSError("Windows reported invalid printer resolutions")
    selected = getattr(devmode, "PrintQuality", 0), getattr(devmode, "YResolution", 0)
    if selected not in values:
        logger.warning("Driver default resolution was not identified; selecting supported value %s", values[0])
        selected = values[0]
    return values, selected


def _print_rate(printer: str, devmode, color: int) -> int | None:
    if devmode is None:
        logger.info("The driver does not provide a default mode for its nominal print rate")
        return None
    devmode.Color = color
    devmode.Fields |= win32con.DM_COLOR
    try:
        rate = win32print.DeviceCapabilities(printer, "", win32con.DC_PRINTRATEPPM, devmode)
    except pywintypes.error:
        logger.warning("Could not read the nominal print rate for %s in color mode %s", printer, color, exc_info=True)
        return None
    if rate <= 0:
        logger.info("The driver does not report a nominal print rate for color mode %s", color)
        return None
    return rate


def media_margins(profile: PrinterProfile, media: str) -> tuple[int, int, int, int]:
    from .jobs import JobOptions
    from .windows import _configure_devmode, _printer_dc

    dimensions = profile.media[media]
    options = JobOptions(
        dimensions,
        1,
        None,
        3,
        None,
        "one-sided",
        profile.default_resolution,
        next(iter(profile.sources.values())),
        next(iter(profile.media_types.values())),
    )
    with printer_handle(profile.printer) as handle:
        mode = _configure_devmode(handle, profile.printer, dimensions, options, False)
    with _printer_dc(profile.printer, mode, require_settings=True) as device:
        x_dpi, y_dpi = device.GetDeviceCaps(88), device.GetDeviceCaps(90)
        left, top = device.GetDeviceCaps(112), device.GetDeviceCaps(113)
        right = device.GetDeviceCaps(110) - left - device.GetDeviceCaps(8)
        bottom = device.GetDeviceCaps(111) - top - device.GetDeviceCaps(10)
    if min(x_dpi, y_dpi) <= 0 or min(left, top, right, bottom) < 0:
        raise OSError("Windows reported invalid printer imageable margins")
    return (
        round(bottom * 2540 / y_dpi),
        round(left * 2540 / x_dpi),
        round(right * 2540 / x_dpi),
        round(top * 2540 / y_dpi),
    )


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
    devmode = properties["pDevMode"]
    resolutions, default_resolution = _resolutions(printer, devmode)
    return PrinterProfile(
        bool(color),
        media,
        default,
        state,
        reasons,
        queued,
        not bool(properties["Status"] & 0x04),
        resolutions,
        default_resolution,
        printer,
        _default_choice(
            printer, win32con.DC_BINS, {1: "main", 4: "manual", 7: "auto"}, getattr(devmode, "DefaultSource", 0), "bin"
        ),
        _default_choice(
            printer,
            win32con.DC_MEDIATYPES,
            {1: "stationery", 2: "transparency", 3: "photographic-glossy"},
            getattr(devmode, "MediaType", 0),
            "type",
        ),
        _print_rate(printer, devmode, win32con.DMCOLOR_MONOCHROME),
        _print_rate(printer, devmode, win32con.DMCOLOR_COLOR) if color else None,
    )
