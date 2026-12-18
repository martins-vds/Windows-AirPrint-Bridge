"""Windows GDI printing with explicit printer, document, DC, and COM lifetimes."""

from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path

import pymupdf
import win32con
import win32gui
import win32print
from pymupdf.mupdf import PDF_PERM_PRINT

from .ipp import IPP_MEDIA_SIZES
from .jobs import DocumentPasswordError, DocumentPermissionError, JobCancelled, JobOptions, JobProgress
from .printers import (
    _STANDARD_FORM_NAMES,
    _get_printer_devmode,
    _paper_sizes_match,
    is_color_printer,
    printer_handle,
)
from .rendering import MONOCHROME_MODES as _MONOCHROME_MODES
from .rendering import (
    RenderSettings,
    document_geometry,
    page_bands,
    prepare_pages,
    render_page,
    want_landscape,
)
from .settings import load_config, logger


@contextmanager
def _com_apartment():
    import pythoncom

    pythoncom.CoInitialize()
    try:
        yield
    finally:
        pythoncom.CoUninitialize()


def _supported_form(printer: str, media: tuple[float, float]) -> int | None:
    try:
        identifiers = win32print.DeviceCapabilities(printer, "", win32con.DC_PAPERS)
        sizes = win32print.DeviceCapabilities(printer, "", win32con.DC_PAPERSIZE)
        for tolerance in (0.1, 3.0):
            for identifier, size in zip(identifiers, sizes):
                if _paper_sizes_match(media, (size["x"] / 10.0, size["y"] / 10.0), tolerance_mm=tolerance):
                    logger.info("Using printer form %d", identifier)
                    return identifier
    except Exception:
        logger.debug("Driver form lookup failed; trying standard forms", exc_info=True)
    return None


def _standard_form(media: tuple[float, float]) -> int | None:
    forms = [(IPP_MEDIA_SIZES[name], getattr(win32con, constant)) for name, constant in _STANDARD_FORM_NAMES]
    forms.append(((105.0, 148.5), win32con.DMPAPER_A6))
    return next((identifier for size, identifier in forms if _paper_sizes_match(media, size)), None)


def _set_paper(devmode, printer: str, media: tuple[float, float]) -> None:
    identifier = _supported_form(printer, media)
    if identifier is None:
        identifier = _standard_form(media)
    devmode.Fields |= win32con.DM_PAPERSIZE
    if identifier is not None:
        devmode.PaperSize = identifier
        return
    devmode.PaperSize = win32con.DMPAPER_USER
    devmode.PaperWidth = int(round(min(media) * 10))
    devmode.PaperLength = int(round(max(media) * 10))
    devmode.Fields |= win32con.DM_PAPERWIDTH | win32con.DM_PAPERLENGTH


def _desired_color(printer: str, color_mode: str | None) -> int | None:
    if color_mode is None:
        return win32con.DMCOLOR_COLOR if is_color_printer(printer) else None
    modes = {
        **dict.fromkeys(_MONOCHROME_MODES, win32con.DMCOLOR_MONOCHROME),
        "color": win32con.DMCOLOR_COLOR,
        "auto": win32con.DMCOLOR_COLOR,
    }
    return modes.get(color_mode)


def _set_job_settings(devmode, options: JobOptions) -> None:
    devmode.Copies = 1
    devmode.Fields |= win32con.DM_COPIES
    if options.resolution is not None:
        devmode.PrintQuality, devmode.YResolution = options.resolution
        devmode.Fields |= win32con.DM_PRINTQUALITY | win32con.DM_YRESOLUTION
    if options.media_source is not None:
        devmode.DefaultSource = options.media_source
        devmode.Fields |= win32con.DM_DEFAULTSOURCE
    if options.media_type is not None:
        devmode.MediaType = options.media_type
        devmode.Fields |= win32con.DM_MEDIATYPE
    if options.sides == "one-sided":
        devmode.Duplex = win32con.DMDUP_SIMPLEX
        devmode.Fields |= win32con.DM_DUPLEX


def _set_color(devmode, printer: str, options: JobOptions) -> None:
    mode = (
        "color"
        if any(override.color_mode == "color" for override in options.document.overrides)
        else options.color_mode
    )
    color = _desired_color(printer, mode)
    if color is not None:
        devmode.Color = color
        devmode.Fields |= win32con.DM_COLOR


def _apply_devmode(
    devmode, printer: str, media: tuple[float, float] | None, options: JobOptions, landscape: bool
) -> None:
    _set_job_settings(devmode, options)
    _set_color(devmode, printer, options)
    devmode.Orientation = win32con.DMORIENT_LANDSCAPE if landscape else win32con.DMORIENT_PORTRAIT
    devmode.Fields |= win32con.DM_ORIENTATION
    if media is not None:
        _set_paper(devmode, printer, media)


def _merge_devmode(handle: int, printer: str, devmode) -> None:
    try:
        result = win32print.DocumentProperties(
            0, handle, printer, devmode, devmode, win32con.DM_IN_BUFFER | win32con.DM_OUT_BUFFER
        )
        if result < 0:
            logger.warning("Driver rejected DEVMODE merge; using direct settings")
    except Exception:
        logger.warning("DEVMODE merge failed; using direct settings", exc_info=True)


def _configure_devmode(
    handle: int, printer: str, media: tuple[float, float] | None, options: JobOptions, landscape: bool
):
    devmode = _get_printer_devmode(handle, printer)
    if devmode is None:
        return None
    try:
        _apply_devmode(devmode, printer, media, options, landscape)
    except Exception:
        logger.exception("Could not configure DEVMODE; using driver defaults")
        return None
    _merge_devmode(handle, printer, devmode)
    return devmode


def _configured_dc(printer: str, devmode):
    import win32ui

    handle = 0
    try:
        handle = win32gui.CreateDC("WINSPOOL", printer, devmode)
        if not handle:
            return None
        return win32ui.CreateDCFromHandle(handle)
    except Exception:
        if handle:
            win32gui.DeleteDC(handle)
        logger.exception("Custom printer DC failed")
        return None


def _default_dc(printer: str):
    import win32ui

    device = win32ui.CreateDC()
    try:
        device.CreatePrinterDC(printer)
    except Exception:
        device.DeleteDC()
        raise
    return device


@contextmanager
def _printer_dc(printer: str, devmode, *, require_settings: bool = False):
    device = _configured_dc(printer, devmode) if devmode is not None else None
    if device is None:
        if require_settings:
            raise OSError("The driver could not apply the requested IPP print settings")
        device = _default_dc(printer)
    try:
        yield device
    finally:
        device.DeleteDC()


def _abort_document(device) -> None:
    try:
        device.AbortDoc()
    except Exception:
        logger.exception("Could not abort the failed print job")


@contextmanager
def _document_job(device, title: str):
    identifier = win32print.StartDoc(device.GetSafeHdc(), (title, None, None, 0))
    try:
        yield identifier
        device.EndDoc()
    except Exception:
        _abort_document(device)
        raise


def _printer_geometry(device) -> tuple[tuple[int, int], tuple[int, int]]:
    dpi = device.GetDeviceCaps(win32con.LOGPIXELSX), device.GetDeviceCaps(win32con.LOGPIXELSY)
    area = device.GetDeviceCaps(win32con.HORZRES), device.GetDeviceCaps(win32con.VERTRES)
    if min(*dpi, *area) <= 0:
        raise ValueError(f"Invalid printer geometry: dpi={dpi}, area={area}")
    return dpi, area


def _check_cancelled(progress: JobProgress | None) -> None:
    if progress:
        progress.check()


def _print_page(
    page: pymupdf.Page,
    device,
    dpi: tuple[int, int],
    area: tuple[int, int],
    settings: RenderSettings,
    monochrome: bool,
    progress: JobProgress | None,
) -> None:
    from PIL import ImageWin

    _check_cancelled(progress)
    device.StartPage()
    image, rectangle = render_page(page, dpi, area, settings.max_dpi, monochrome, max_bytes=settings.max_raster_bytes)
    with closing(image):
        for band, destination in page_bands(image, rectangle):
            with closing(band):
                _check_cancelled(progress)
                ImageWin.Dib(band).draw(device.GetHandleOutput(), destination)
    device.EndPage()


def _page_order(count: int, reverse: bool) -> range:
    return range(count - 1, -1, -1) if reverse else range(count)


def _print_copies(
    document: pymupdf.Document,
    device,
    dpi: tuple[int, int],
    area: tuple[int, int],
    settings: RenderSettings,
    options: JobOptions,
    progress: JobProgress | None,
    pages: tuple[int, ...],
) -> None:
    for _ in range(options.copies):
        for position in _page_order(len(pages), settings.reverse_page_order):
            index = pages[position]
            monochrome = _page_color(options, index + 1) in _MONOCHROME_MODES
            _print_page(document[index], device, dpi, area, settings, monochrome, progress)


def _page_color(options: JobOptions, number: int) -> str | None:
    mode = options.color_mode
    for override in options.document.overrides:
        if override.applies(1, number):
            mode = override.color_mode
    return mode


def _selected_pages(count: int, options: JobOptions) -> tuple[int, ...]:
    if not options.document.page_ranges:
        return tuple(range(count))
    return tuple(index for low, high in options.document.page_ranges for index in range(low - 1, min(high, count)))


def _authenticate_document(document: pymupdf.Document, password: bytes | None) -> int:
    try:
        secret = (password or b"").decode("utf-8")
    except UnicodeDecodeError:
        raise DocumentPasswordError("The PDF could not be unlocked") from None
    authenticated = document.authenticate(secret)
    if not authenticated:
        raise DocumentPasswordError("The PDF could not be unlocked")
    return authenticated


def _document_authorization(document: pymupdf.Document, password: bytes | None) -> int:
    if document.needs_pass:
        return _authenticate_document(document, password)
    if password is None:
        return 0
    if document.permissions & PDF_PERM_PRINT:
        return 0
    return _authenticate_document(document, password)


def _unlock_document(document: pymupdf.Document, password: bytes | None) -> None:
    authenticated = _document_authorization(document, password)
    if not (authenticated & 4 or document.permissions & PDF_PERM_PRINT):
        raise DocumentPermissionError("The PDF does not permit printing")


def _document_title(path: str, job_name: str | None) -> str:
    return (job_name or "").strip() or Path(path).name


def _queue_document(
    document: pymupdf.Document,
    device,
    settings: RenderSettings,
    options: JobOptions,
    landscape: bool,
    path: str,
    progress: JobProgress | None,
) -> int | None:
    dpi, area = _printer_geometry(device)
    pages = _selected_pages(len(document), options)
    prepare_pages(document, area, options.orientation_requested, settings.auto_rotate_to_fit, landscape)
    if progress:
        progress.plan(len(pages) * options.copies)
    if not pages:
        return None
    try:
        _check_cancelled(progress)
        with _document_job(device, _document_title(path, options.job_name)) as identifier:
            if progress:
                progress.started(identifier)
                progress.check()
            _print_copies(document, device, dpi, area, settings, options, progress, pages)
            _check_cancelled(progress)
    except Exception:
        _check_cancelled(progress)
        raise
    return identifier


def _spool_options(
    media_size_mm: tuple[float, float] | None,
    copies: int,
    color_mode: str | None,
    orientation_requested: int | None,
    job_name: str | None,
    sides: str | None,
) -> JobOptions:
    normalized_color = color_mode.strip().lower() if color_mode else None
    if sides not in (None, "one-sided"):
        raise ValueError("Only one-sided printing can be explicitly selected")
    return JobOptions(
        media_size_mm,
        max(1, min(99, int(copies))),
        normalized_color,
        orientation_requested,
        job_name,
        sides,
    )


def spool_to_printer(
    file_path: str,
    printer_name: str,
    media_size_mm: tuple[float, float] | None = None,
    copies: int = 1,
    color_mode: str | None = None,
    orientation_requested: int | None = None,
    job_name: str | None = None,
    progress: JobProgress | None = None,
    sides: str | None = None,
    *,
    options: JobOptions | None = None,
    document_password: bytes | None = None,
) -> int | None:
    """Rasterize and queue a collated document, releasing all acquired Windows resources."""
    options = options or _spool_options(media_size_mm, copies, color_mode, orientation_requested, job_name, sides)
    media_size_mm = options.media_size_mm
    orientation_requested = options.orientation_requested
    try:
        settings = RenderSettings.from_config(load_config())
        with _com_apartment(), pymupdf.open(file_path) as document:
            _unlock_document(document, document_password)
            detected_media, document_landscape = document_geometry(document)
            if media_size_mm is None:
                media_size_mm = detected_media
            landscape = want_landscape(
                orientation_requested, media_size_mm, document_landscape, settings.auto_rotate_to_fit
            )
            with printer_handle(printer_name) as handle:
                devmode = _configure_devmode(handle, printer_name, media_size_mm, options, landscape)
                with _printer_dc(printer_name, devmode, require_settings=options.sides is not None) as device:
                    identifier = _queue_document(document, device, settings, options, landscape, file_path, progress)
        logger.info("Document successfully spooled to %s", printer_name)
        return identifier
    except JobCancelled:
        logger.info("Printing cancelled for %s", file_path)
        raise
    except Exception:
        logger.exception("Printing failed for %s", file_path)
        raise
