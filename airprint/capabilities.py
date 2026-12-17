"""IPP capability declarations shared with AirPrint discovery."""

from __future__ import annotations

import socket
import struct
import uuid
from collections.abc import Iterable

from .device import PrinterProfile, printer_profile
from .ipp import (
    _encode_attribute,
    _encode_beg_collection,
    _encode_boolean_attribute,
    _encode_end_collection,
    _encode_media_size_member,
    _encode_member_integer,
    _encode_range_attribute,
    _encode_text_attribute,
)
from .settings import (
    IPP_OP_CANCEL_JOB,
    IPP_OP_GET_JOB_ATTRIBUTES,
    IPP_OP_GET_JOBS,
    IPP_OP_GET_PRINTER_ATTRIBUTES,
    IPP_OP_PRINT_JOB,
    IPP_OP_VALIDATE_JOB,
    IPP_PORT,
    IPP_TAG_CHARSET,
    IPP_TAG_ENUM,
    IPP_TAG_INTEGER,
    IPP_TAG_KEYWORD,
    IPP_TAG_LANGUAGE,
    IPP_TAG_MIMETYPE,
    IPP_TAG_NAME,
    IPP_TAG_PRINTER,
    IPP_TAG_TEXT,
    IPP_TAG_URI,
    logger,
)


def printer_uuid(printer_name: str, hostname: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{printer_name}@{hostname}"))


def urf_capabilities(color: bool) -> tuple[str, ...]:
    color_modes = ("SRGB24",) if color else ()
    return ("W8", *color_modes, "V1.4", "RS300-600", "DM1")


def _values(tag: int, name: str, values: Iterable[bytes]) -> bytes:
    return b"".join(_encode_attribute(tag, name if index == 0 else "", value) for index, value in enumerate(values))


def _texts(name: str, *values: str, tag: int = IPP_TAG_KEYWORD) -> bytes:
    return _values(tag, name, (value.encode("utf-8") for value in values))


def _integers(name: str, *values: int, tag: int = IPP_TAG_INTEGER) -> bytes:
    return _values(tag, name, (struct.pack("!i", value) for value in values))


def _identity(printer_name: str, host_ip: str, hostname: str) -> bytes:
    display = f"{printer_name} ({hostname})"
    return b"".join(
        _encode_text_attribute(tag, name, value)
        for tag, name, value in (
            (IPP_TAG_URI, "printer-uri-supported", f"ipp://{host_ip}:{IPP_PORT}/ipp/print"),
            (IPP_TAG_KEYWORD, "uri-security-supported", "none"),
            (IPP_TAG_KEYWORD, "uri-authentication-supported", "none"),
            (IPP_TAG_NAME, "printer-name", printer_name),
            (IPP_TAG_TEXT, "printer-info", display),
            (IPP_TAG_TEXT, "printer-location", f"PC: {hostname}"),
            (IPP_TAG_TEXT, "printer-make-and-model", display),
            (IPP_TAG_URI, "printer-uuid", f"urn:uuid:{printer_uuid(printer_name, hostname)}"),
            (IPP_TAG_URI, "printer-more-info", f"http://{host_ip}:{IPP_PORT}/"),
        )
    )


def _fixed_capabilities() -> bytes:
    return b"".join(
        (
            _texts(
                "document-format-supported",
                "application/pdf",
                "image/urf",
                "image/jpeg",
                "image/png",
                "image/pwg-raster",
                "application/octet-stream",
                tag=IPP_TAG_MIMETYPE,
            ),
            _texts("document-format-default", "application/pdf", tag=IPP_TAG_MIMETYPE),
            _integers(
                "operations-supported",
                IPP_OP_PRINT_JOB,
                IPP_OP_VALIDATE_JOB,
                IPP_OP_CANCEL_JOB,
                IPP_OP_GET_JOB_ATTRIBUTES,
                IPP_OP_GET_JOBS,
                IPP_OP_GET_PRINTER_ATTRIBUTES,
                tag=IPP_TAG_ENUM,
            ),
            _texts("charset-configured", "utf-8", tag=IPP_TAG_CHARSET),
            _texts("charset-supported", "utf-8", tag=IPP_TAG_CHARSET),
            _texts("natural-language-configured", "en-us", tag=IPP_TAG_LANGUAGE),
            _texts("generated-natural-language-supported", "en-us", tag=IPP_TAG_LANGUAGE),
            _integers("orientation-requested-default", 3, tag=IPP_TAG_ENUM),
            _integers("orientation-requested-supported", 3, 4, 5, 6, tag=IPP_TAG_ENUM),
            _texts("sides-default", "one-sided"),
            _texts("sides-supported", "one-sided"),
            _encode_range_attribute("copies-supported", 1, 99),
            _integers("copies-default", 1),
            _texts("ipp-versions-supported", "1.1", "2.0"),
            _encode_boolean_attribute("multiple-document-jobs-supported", False),
            _texts("pdl-override-supported", "not-attempted"),
            _texts("compression-supported", "none"),
            _texts("which-jobs-supported", "not-completed", "completed", "all"),
        )
    )


def _color_attributes(color: bool) -> bytes:
    modes = ("monochrome", "color") if color else ("monochrome",)
    raster_types = ("sgray_8", "srgb_8") if color else ("sgray_8",)
    return b"".join(
        (
            _encode_boolean_attribute("color-supported", color),
            _texts("print-color-mode-supported", *modes),
            _texts("print-color-mode-default", modes[-1]),
            _texts("pwg-raster-document-type-supported", *raster_types),
            _texts("urf-supported", *urf_capabilities(color)),
        )
    )


def _media_size_collection(name: str, width: float, height: float) -> bytes:
    return (
        _encode_beg_collection(name)
        + _encode_member_integer("x-dimension", int(round(width * 100)))
        + _encode_member_integer("y-dimension", int(round(height * 100)))
        + _encode_end_collection()
    )


def _media_collections(media: dict[str, tuple[float, float]]) -> bytes:
    sizes = []
    database = []
    for index, (width, height) in enumerate(media.values()):
        sizes.append(_media_size_collection("media-size-supported" if index == 0 else "", width, height))
        database.append(_media_collection("media-col-database" if index == 0 else "", width, height))
    return b"".join(sizes + database)


def _media_collection(name: str, width: float, height: float) -> bytes:
    return _encode_beg_collection(name) + _encode_media_size_member(width, height) + _encode_end_collection()


def _media_attributes(default: str, media: dict[str, tuple[float, float]]) -> bytes:
    width, height = media[default]
    ready = _media_collection("media-col-default", width, height)
    return b"".join(
        (
            _texts("media-default", default),
            _texts("media-supported", *media),
            _texts("media-col-supported", "media-size"),
            ready,
            _media_collections(media),
        )
    )


def _live_status(profile: PrinterProfile) -> bytes:
    return b"".join(
        (
            _integers("printer-state", profile.state, tag=IPP_TAG_ENUM),
            _texts("printer-state-reasons", *profile.reasons),
            _integers("queued-job-count", profile.queued),
            _encode_boolean_attribute("printer-is-accepting-jobs", profile.accepting),
        )
    )


def _build_printer_attributes(printer_name: str, host_ip: str) -> bytes:
    hostname = socket.gethostname()
    profile = printer_profile(printer_name)
    logger.info("Active printer default media detected: %s", profile.default_media)
    return b"".join(
        (
            bytes([IPP_TAG_PRINTER]),
            _identity(printer_name, host_ip, hostname),
            _fixed_capabilities(),
            _live_status(profile),
            _color_attributes(profile.color),
            _media_attributes(profile.default_media, profile.media),
        )
    )
