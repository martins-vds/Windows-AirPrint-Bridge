"""Windows printer selection and initialized driver settings."""

from __future__ import annotations

import winreg
from contextlib import contextmanager
from itertools import chain, count, filterfalse

import pywintypes
import win32con
import win32print

from .ipp import IPP_MEDIA_SIZES
from .settings import load_config, logger

_VIRTUAL_PRINTER_PREFIXES: tuple[str, ...] = (
    "microsoft print to pdf",
    "microsoft xps document writer",
    "onenote",
    "send to onenote",
    "fax",
)


@contextmanager
def printer_handle(name: str):
    handle = win32print.OpenPrinter(name)
    try:
        yield handle
    finally:
        win32print.ClosePrinter(handle)


def _is_virtual_printer(name: str) -> bool:
    """Return True if *name* is a built-in Windows virtual/non-physical printer."""
    lower = name.strip().lower()
    return any(lower.startswith(prefix) for prefix in _VIRTUAL_PRINTER_PREFIXES)


def _get_installed_printers() -> list[str]:
    """Return a list of all currently installed local and network printers."""
    try:
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        names = (entry[2] for entry in win32print.EnumPrinters(flags))
        return list(filter(None, names))
    except Exception:
        logger.debug("EnumPrinters failed", exc_info=True)
        return []


def _is_user_sid(sid: str) -> bool:
    return sid.startswith("S-1-5-21-") and not sid.endswith("_Classes")


def _user_sids():
    for index in count():
        try:
            sid = winreg.EnumKey(winreg.HKEY_USERS, index)
        except OSError:
            return
        if _is_user_sid(sid):
            yield sid


def _registry_printer(sid: str) -> str | None:
    path = f"{sid}\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Windows"
    try:
        with winreg.OpenKey(winreg.HKEY_USERS, path, 0, winreg.KEY_READ) as key:
            device, _ = winreg.QueryValueEx(key, "Device")
    except OSError:
        return None
    if not isinstance(device, str):
        return None
    return device.split(",")[0].strip() or None


def _get_user_registry_default_printers() -> list[str]:
    """Read interactive users' defaults when the bridge runs as SYSTEM."""
    results = []
    for sid in _user_sids():
        printer = _registry_printer(sid)
        if printer:
            results.append(printer)
    return list(dict.fromkeys(results))


def _configured_printer(name: str, installed: dict[str, str]) -> str | None:
    if not name:
        return None
    if name.lower() in installed:
        return installed[name.lower()]
    logger.warning("Configured printer '%s' not found in installed printers %s", name, list(installed.values()))
    if not installed:
        return name
    return None


def _read_default(getter) -> str | None:
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:
        logger.debug("Default printer lookup failed", exc_info=True)
        return None


def _default_candidates() -> list[str]:
    candidates = _get_user_registry_default_printers()
    for name in ("GetDefaultPrinterW", "GetDefaultPrinter"):
        candidate = _read_default(getattr(win32print, name, None))
        if candidate:
            candidates.append(candidate)
    return list(dict.fromkeys(candidates))


def _valid_candidates(candidates: list[str], installed: dict[str, str]) -> list[str]:
    if not installed:
        return candidates
    return [installed[name.lower()] for name in candidates if name.lower() in installed]


def _choose_printer(candidates: list[str], installed: list[str]) -> str:
    valid = _valid_candidates(candidates, {name.lower(): name for name in installed})
    physical = filterfalse(_is_virtual_printer, chain(valid, installed))
    return next(chain(physical, valid, installed), "")


def get_default_printer() -> str:
    """Resolve configured, user-default and installed printers, preferring physical devices."""
    installed = _get_installed_printers()
    installed_map = {p.lower(): p for p in installed}
    config = load_config()
    configured_name = str(config.get("printer_name") or "").strip()
    configured = _configured_printer(configured_name, installed_map)
    if configured is not None:
        return configured
    chosen = _choose_printer(_default_candidates(), installed)
    logger.info("Default Windows printer: %s (installed: %s)", chosen, installed)
    return chosen


def _driver_devmode(hprinter: int, printer_name: str):
    size = win32print.DocumentProperties(0, hprinter, printer_name, None, None, 0)
    if size <= 0:
        return None
    extra = max(0, size - pywintypes.DEVMODEType().Size)
    devmode = pywintypes.DEVMODEType(extra)
    result = win32print.DocumentProperties(0, hprinter, printer_name, devmode, None, win32con.DM_OUT_BUFFER)
    if result < 0:
        return None
    return devmode


def _get_printer_devmode(hprinter: int, printer_name: str):
    """Initialize driver-private DEVMODE data, falling back to level-2 printer properties."""
    try:
        devmode = _driver_devmode(hprinter, printer_name)
        if devmode is not None:
            return devmode
    except Exception:
        logger.debug("DocumentProperties(DM_OUT_BUFFER) failed for '%s'", printer_name)

    try:
        props = win32print.GetPrinter(hprinter, 2)
        return props.get("pDevMode")
    except Exception:
        logger.debug("GetPrinter failed for '%s'", printer_name, exc_info=True)
        return None


def _devmode_color(printer_name: str) -> bool:
    with printer_handle(printer_name) as handle:
        devmode = _get_printer_devmode(handle, printer_name)
        if devmode is None:
            return True
        if devmode.Fields & win32con.DM_COLOR:
            return devmode.Color == win32con.DMCOLOR_COLOR
        return True


def is_color_printer(printer_name: str) -> bool:
    """Return True if the Windows printer supports color printing."""
    try:
        dc_colordevice = getattr(win32con, "DC_COLORDEVICE", 32)
        res = win32print.DeviceCapabilities(printer_name, "", dc_colordevice)
        if res >= 0:
            color_capable = bool(res)
            logger.info(
                "Printer '%s' DC_COLORDEVICE=%d (color=%s)",
                printer_name,
                res,
                color_capable,
            )
            return color_capable
    except Exception:
        logger.debug("DeviceCapabilities(DC_COLORDEVICE) failed for '%s'", printer_name)

    try:
        return _devmode_color(printer_name)
    except Exception:
        logger.debug("DEVMODE color lookup failed for '%s'; assuming color", printer_name, exc_info=True)
        return True


def _paper_sizes_match(first: tuple[float, float], second: tuple[float, float], *, tolerance_mm: float = 3.0) -> bool:
    return all(abs(left - right) < tolerance_mm for left, right in zip(sorted(first), sorted(second)))


_STANDARD_FORM_NAMES = (
    ("iso_a4_210x297mm", "DMPAPER_A4"),
    ("iso_a3_297x420mm", "DMPAPER_A3"),
    ("iso_a5_148x210mm", "DMPAPER_A5"),
    ("iso_a6_105x148mm", "DMPAPER_A6"),
    ("na_letter_8.5x11in", "DMPAPER_LETTER"),
    ("na_legal_8.5x14in", "DMPAPER_LEGAL"),
)


def _custom_media(devmode) -> str:
    if min(devmode.PaperWidth, devmode.PaperLength) <= 0:
        return "iso_a4_210x297mm"
    size = devmode.PaperWidth / 10.0, devmode.PaperLength / 10.0
    return next(
        (name for name, dimensions in IPP_MEDIA_SIZES.items() if _paper_sizes_match(size, dimensions)),
        "iso_a4_210x297mm",
    )


def _devmode_media(devmode) -> str:
    if devmode is None:
        return "iso_a4_210x297mm"
    standard = {getattr(win32con, constant): name for name, constant in _STANDARD_FORM_NAMES}
    return standard.get(devmode.PaperSize) or _custom_media(devmode)


def get_default_media(printer_name: str) -> str:
    try:
        with printer_handle(printer_name) as handle:
            return _devmode_media(_get_printer_devmode(handle, printer_name))
    except Exception:
        logger.debug("Could not read printer media; using A4", exc_info=True)
        return "iso_a4_210x297mm"
