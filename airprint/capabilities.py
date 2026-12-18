"""IPP capability declarations shared with AirPrint discovery."""

from __future__ import annotations

import socket
import struct
import uuid
from collections.abc import Iterable, Mapping

from .device import MEDIA_MARGIN_NAMES, PrinterProfile, media_margins, printer_profile
from .identification import Identification
from .ipp import (
    _encode_attribute,
    _encode_beg_collection,
    _encode_boolean_attribute,
    _encode_end_collection,
    _encode_media_col_entry,
    _encode_member_integer,
    _encode_range_attribute,
    _encode_text_attribute,
)
from .limits import ResourceLimits
from .metadata import descriptions, print_rates, status_times
from .network import administration_url, uri_authority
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
    load_config,
    logger,
)
from .tracking import JobRegistry
from .validation import JOB_TEMPLATE_ATTRIBUTES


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


def _label(value: str) -> str:
    return value.encode("utf-8")[:127].decode("utf-8", errors="ignore")


def _identity(printer_name: str, host_ip: str, hostname: str, tls_enabled: bool = False, port: int = IPP_PORT) -> bytes:
    display = f"{printer_name} ({hostname})"
    authority = uri_authority(host_ip, port)
    schemes = (("ipp", "none"), ("ipps", "tls")) if tls_enabled else (("ipp", "none"),)
    uris = _texts(
        "printer-uri-supported", *(f"{scheme}://{authority}/ipp/print" for scheme, _ in schemes), tag=IPP_TAG_URI
    )
    security = _texts("uri-security-supported", *(security for _, security in schemes))
    authentication = _texts("uri-authentication-supported", *(("none",) * len(schemes)))
    return (
        uris
        + security
        + authentication
        + b"".join(
            _encode_text_attribute(tag, name, value)
            for tag, name, value in (
                (IPP_TAG_NAME, "printer-name", _label(printer_name)),
                (IPP_TAG_TEXT, "printer-info", _label(display)),
                (IPP_TAG_TEXT, "printer-location", _label(f"PC: {hostname}")),
                (IPP_TAG_TEXT, "printer-make-and-model", "Windows AirPrint Bridge"),
                (IPP_TAG_URI, "printer-uuid", f"urn:uuid:{printer_uuid(printer_name, hostname)}"),
                (IPP_TAG_URI, "printer-more-info", administration_url(host_ip, port, tls_enabled)),
            )
        )
    )


def _fixed_capabilities(limits: ResourceLimits, identification: Identification | None = None) -> bytes:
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
                5,
                6,
                IPP_OP_CANCEL_JOB,
                IPP_OP_GET_JOB_ATTRIBUTES,
                IPP_OP_GET_JOBS,
                IPP_OP_GET_PRINTER_ATTRIBUTES,
                0x39,
                0x3B,
                *((0x3C,) if identification is not None else ()),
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
            _texts("pdl-override-supported", "attempted"),
            _texts("compression-supported", "none"),
            _texts("which-jobs-supported", "not-completed", "completed", "all"),
            _texts("output-bin-default", "auto"),
            _texts("output-bin-supported", "auto"),
            _integers("print-quality-default", 4, tag=IPP_TAG_ENUM),
            _integers("print-quality-supported", 4, tag=IPP_TAG_ENUM),
            _integers("finishings-default", 3, tag=IPP_TAG_ENUM),
            _integers("finishings-supported", 3, tag=IPP_TAG_ENUM),
            _encode_boolean_attribute("job-ids-supported", True),
            _encode_boolean_attribute("requesting-user-uri-supported", True),
            _encode_boolean_attribute("preferred-attributes-supported", False),
            _texts("ipp-features-supported", "ipp-everywhere", "ipp-everywhere-server", "page-overrides"),
            _texts(
                "job-creation-attributes-supported",
                "job-name",
                "requesting-user-name",
                "requesting-user-uri",
                "document-format",
                "ipp-attribute-fidelity",
                *sorted(JOB_TEMPLATE_ATTRIBUTES),
            ),
            _encode_attribute(0x13, "job-constraints-supported", b""),
            _encode_attribute(0x13, "job-resolvers-supported", b""),
            _integers("multiple-operation-time-out", limits.multi_operation_timeout_seconds),
            _texts("multiple-operation-time-out-action", "abort-job"),
            _texts("multiple-document-handling-default", "separate-documents-collated-copies"),
            _texts("multiple-document-handling-supported", "separate-documents-collated-copies"),
            _encode_boolean_attribute("page-ranges-supported", True),
            _texts("overrides-supported", "pages", "document-numbers", "print-color-mode"),
            _integers("document-password-supported", 1023),
            (
                _texts("identify-actions-default", *identification.actions)
                if identification is not None
                else _encode_attribute(0x13, "identify-actions-default", b"")
            ),
            (
                _texts("identify-actions-supported", *identification.actions)
                if identification is not None
                else _encode_attribute(0x13, "identify-actions-supported", b"")
            ),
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


def _media_collections(profile: PrinterProfile, margins: dict[str, tuple[int, int, int, int]]) -> bytes:
    sizes = []
    database = []
    for index, (keyword, (width, height)) in enumerate(profile.media.items()):
        sizes.append(_media_size_collection("media-size-supported" if index == 0 else "", width, height))
        database.append(_media_collection("media-col-database" if index == 0 else "", keyword, profile, margins))
    return b"".join(sizes + database)


def _media_collection(
    name: str, keyword: str, profile: PrinterProfile, margins: dict[str, tuple[int, int, int, int]]
) -> bytes:
    return _encode_media_col_entry(
        name, *profile.media[keyword], margins[keyword], next(iter(profile.sources)), next(iter(profile.media_types))
    )


def _ready_choice(entry: Mapping[str, object], key: str, supported: Mapping[str, object]) -> str:
    value = entry[key]
    if not isinstance(value, str) or value not in supported:
        raise ValueError(f"printer_media_ready has an unsupported {key}: {value!r}")
    return value


def _ready_stock(entry: object, profile: PrinterProfile) -> tuple[str, str, str]:
    if not isinstance(entry, dict) or set(entry) != {"media", "media-source", "media-type"}:
        raise ValueError("printer_media_ready entries require media, media-source, and media-type")
    return (
        _ready_choice(entry, "media", profile.media),
        _ready_choice(entry, "media-source", profile.sources),
        _ready_choice(entry, "media-type", profile.media_types),
    )


def _loaded_stock(profile: PrinterProfile) -> list[tuple[str, str, str]]:
    configured = load_config().get("printer_media_ready")
    if configured is None:
        return []
    if not isinstance(configured, list):
        raise ValueError("printer_media_ready must be a list of loaded stock, or null")
    stock = [_ready_stock(entry, profile) for entry in configured]
    if len(set(stock)) != len(stock):
        raise ValueError("printer_media_ready contains duplicate loaded stock")
    return stock


def _ready_media(profile: PrinterProfile, margins: dict[str, tuple[int, int, int, int]]) -> bytes:
    stock = _loaded_stock(profile)
    if not stock:
        return _encode_attribute(0x13, "media-ready", b"") + _encode_attribute(0x13, "media-col-ready", b"")
    return _texts("media-ready", *dict.fromkeys(media for media, _, _ in stock)) + b"".join(
        _encode_media_col_entry(
            "media-col-ready" if index == 0 else "", *profile.media[media], margins[media], source, kind
        )
        for index, (media, source, kind) in enumerate(stock)
    )


def _media_attributes(profile: PrinterProfile) -> bytes:
    margins = {name: media_margins(profile, name) for name in profile.media}
    return b"".join(
        (
            _texts("media-default", profile.default_media),
            _texts("media-supported", *profile.media),
            _texts("media-col-supported", "media-size", *MEDIA_MARGIN_NAMES, "media-source", "media-type"),
            _texts("media-source-supported", *profile.sources),
            _texts("media-type-supported", *profile.media_types),
            _ready_media(profile, margins),
            _media_collection("media-col-default", profile.default_media, profile, margins),
            _media_collections(profile, margins),
            b"".join(
                _integers(name + "-supported", *sorted({value[index] for value in margins.values()}))
                for index, name in enumerate(MEDIA_MARGIN_NAMES)
            ),
        )
    )


def _live_status(profile: PrinterProfile) -> bytes:
    return b"".join(
        (
            _integers("printer-state", profile.state, tag=IPP_TAG_ENUM),
            _texts("printer-state-reasons", *profile.reasons),
            _integers("queued-job-count", profile.queued),
            _encode_boolean_attribute("printer-is-accepting-jobs", profile.accepting),
            _texts("printer-state-message", ", ".join(profile.reasons), tag=IPP_TAG_TEXT),
            _encode_attribute(0x30, "printer-alert", b"" if profile.reasons == ("none",) else b"code=other"),
            _texts(
                "printer-alert-description",
                "" if profile.reasons == ("none",) else ", ".join(profile.reasons),
                tag=IPP_TAG_TEXT,
            ),
        )
    )


def _resolution_attributes(profile: PrinterProfile) -> bytes:
    return b"".join(
        (
            _values(
                0x32, "printer-resolution-supported", (struct.pack("!iiB", *value, 3) for value in profile.resolutions)
            ),
            _encode_attribute(0x32, "printer-resolution-default", struct.pack("!iiB", *profile.default_resolution, 3)),
            _values(
                0x32,
                "pwg-raster-document-resolution-supported",
                (struct.pack("!iiB", *value, 3) for value in profile.resolutions),
            ),
        )
    )


def _build_printer_attributes(
    printer_name: str,
    host_ip: str,
    *,
    tls_enabled: bool = False,
    jobs: JobRegistry | None = None,
    port: int = IPP_PORT,
    identification: Identification | None = None,
) -> bytes:
    hostname = socket.gethostname()
    profile = printer_profile(printer_name)
    logger.info("Active printer default media detected: %s", profile.default_media)
    configuration = b"".join(
        (
            _identity(printer_name, host_ip, hostname, tls_enabled, port),
            _fixed_capabilities(jobs.limits if jobs is not None else ResourceLimits(), identification),
            _resolution_attributes(profile),
            _color_attributes(profile.color),
            _media_attributes(profile),
            descriptions(host_ip, port),
            print_rates(profile),
        )
    )
    state = _live_status(profile)
    return bytes([IPP_TAG_PRINTER]) + configuration + state + status_times(profile, configuration, state, jobs)
