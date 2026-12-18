"""Shared Print-Job and Validate-Job policy, without creating or spooling a job."""

from __future__ import annotations

import struct
from dataclasses import dataclass, replace

from .device import MEDIA_MARGIN_NAMES, PrinterProfile, media_margins, printer_profile
from .ipp import (
    _encode_attribute,
    _encode_enum_attribute,
    _encode_integer_attribute,
    _encode_text_attribute,
)
from .jobs import DocumentOptions, JobOptions, PageOverride
from .limits import ResourceLimits, check_budget
from .printers import _paper_sizes_match
from .raster import detect_file_type
from .requests import Field, IPPError, Request, Value, encode_field

TemplateValue = str | int | tuple[int, int] | DocumentOptions

DOCUMENT_FORMATS = (
    "application/pdf",
    "image/urf",
    "image/jpeg",
    "image/png",
    "image/pwg-raster",
    "application/octet-stream",
)


def document_password(request: Request, *, secure: bool) -> bytes | None:
    if "document-password" not in request.fields:
        return None
    if not secure or request.operation not in (2, 6):
        raise IPPError(0x0400, "document-password is only allowed with a document over TLS")
    return _password_octets(request)


def _password_octets(request: Request) -> bytes:
    values = request.values("document-password", 0x30)
    if len(values) != 1:
        raise IPPError(0x0400, "document-password must be one octetString of at most 1023 bytes")
    password = values[0].octets()
    if len(password) > 1023:
        raise IPPError(0x0400, "document-password must be one octetString of at most 1023 bytes")
    return password


@dataclass(frozen=True)
class ValidatedJob:
    options: JobOptions
    owner: str
    name: str
    unsupported: bytes
    owner_uri: str | None = None


def _document_format(request: Request, mime: str) -> None:
    if not request.document:
        if request.operation == 2:
            raise IPPError(0x0400, "Print-Job requires document data")
        return
    _, detected = detect_file_type(request.document)
    if detected == "application/octet-stream":
        raise IPPError(0x040A, "The document format cannot be detected")
    if mime not in ("application/octet-stream", detected):
        raise IPPError(0x0411, "The document does not match document-format")


def validate_format(request: Request) -> None:
    if request.text("compression", default="none") != "none":
        raise IPPError(0x040F, "Compressed IPP requests are not supported")
    mime = request.text("document-format", 0x49, default="application/pdf").lower()
    if mime not in DOCUMENT_FORMATS:
        raise IPPError(0x040A, "Unsupported document format")
    if request.operation in (2, 6):
        _document_format(request, mime)


def _scalar(field: Field, tag: int) -> Value | None:
    if field.group != 2 or len(field.values) != 1 or field.values[0].tag != tag:
        return None
    return field.values[0]


def _choice(field: Field, choices: tuple[str, ...]) -> str | None:
    value = _scalar(field, 0x44)
    if value is not None and value.text() in choices:
        return value.text()
    return None


def _integer(field: Field, minimum: int, maximum: int, tag: int = 0x21) -> int | None:
    value = _scalar(field, tag)
    if value is not None and minimum <= value.integer() <= maximum:
        return value.integer()
    return None


def _dimension(members: dict[str, list[Value]], name: str) -> float | None:
    values = members.get(name, [])
    if len(values) != 1 or values[0].tag != 0x21 or values[0].integer() <= 0:
        return None
    return values[0].integer() / 100.0


def _one_collection(values: list[Value], keys: set[str]) -> dict[str, list[Value]] | None:
    if len(values) != 1:
        return None
    members = values[0].data
    if not isinstance(members, dict):
        return None
    if set(members) != keys:
        return None
    return members


def _matching_media(members: dict[str, list[Value]], profile: PrinterProfile) -> str | None:
    width, height = _dimension(members, "x-dimension"), _dimension(members, "y-dimension")
    if width is None or height is None:
        return None
    return next(
        (
            keyword
            for keyword, dimensions in profile.media.items()
            if _paper_sizes_match((width, height), dimensions, tolerance_mm=0.1)
        ),
        None,
    )


def _media_collection(field: Field) -> dict[str, list[Value]] | None:
    if len(field.values) != 1 or not isinstance(field.values[0].data, dict):
        return None
    collection = field.values[0].data
    allowed = {*MEDIA_MARGIN_NAMES, "media-size", "media-source", "media-type"}
    if not collection or not set(collection).issubset(allowed):
        return None
    return collection


def _collection_medium(collection: dict[str, list[Value]], profile: PrinterProfile) -> str | None:
    if "media-size" not in collection:
        return profile.default_media
    members = _one_collection(collection["media-size"], {"x-dimension", "y-dimension"})
    return _matching_media(members, profile) if members is not None else None


def _media_margins_match(collection: dict[str, list[Value]], profile: PrinterProfile, media: str) -> bool:
    if not set(MEDIA_MARGIN_NAMES).intersection(collection):
        return True
    return all(
        _integer(Field(2, collection[name]), margin, margin) is not None
        for name, margin in zip(MEDIA_MARGIN_NAMES, media_margins(profile, media), strict=True)
        if name in collection
    )


def _collection_media(field: Field, profile: PrinterProfile) -> str | None:
    collection = _media_collection(field)
    if collection is None:
        return None
    media = _collection_medium(collection, profile)
    if media is None:
        return None
    if not _media_members(collection, profile):
        return None
    if not _media_margins_match(collection, profile, media):
        return None
    return media


def _media_members(collection: dict[str, list[Value]], profile: PrinterProfile) -> bool:
    for name, choices in (("media-source", profile.sources), ("media-type", profile.media_types)):
        if name in collection and _choice(Field(2, collection[name]), tuple(choices)) is None:
            return False
    return True


def _choices(profile: PrinterProfile) -> dict[str, tuple[str, ...]]:
    return {
        "media": tuple(profile.media),
        "sides": ("one-sided",),
        "print-color-mode": ("monochrome", "color") if profile.color else ("monochrome",),
        "output-bin": ("auto",),
        "multiple-document-handling": ("separate-documents-collated-copies",),
    }


def _range_value(value: Value) -> tuple[int, int]:
    if value.tag != 0x33:
        raise IPPError(0x0400, "Page selectors must contain rangeOfInteger values")
    low, high = struct.unpack("!ii", value.octets())
    if low <= 0 or high < low:
        raise IPPError(0x0400, "Page selectors must be positive, ascending, and non-overlapping")
    return low, high


def _ranges(values: list[Value] | None) -> tuple[tuple[int, int], ...]:
    if values is None:
        return ((1, 2**31 - 1),)
    result: list[tuple[int, int]] = []
    previous = 0
    for value in values:
        low, high = _range_value(value)
        if low <= previous:
            raise IPPError(0x0400, "Page selectors must be positive, ascending, and non-overlapping")
        result.append((low, high))
        previous = high
    return tuple(result)


def _override_selectors(members: dict[str, list[Value]]) -> None:
    names = list(members)
    selectors = ["pages"]
    if "document-numbers" in members:
        selectors.append("document-numbers")
    if names[: len(selectors)] != selectors:
        raise IPPError(0x0400, "Override selectors must begin with pages followed by document-numbers")
    if not set(names).difference(selectors):
        raise IPPError(0x0400, "An override requires pages first and an overriding job attribute")


def _override(value: Value, profile: PrinterProfile) -> PageOverride | None:
    if value.tag != 0x34 or not isinstance(value.data, dict):
        return None
    members = value.data
    _override_selectors(members)
    if set(members).difference({"pages", "document-numbers", "print-color-mode"}):
        return None
    mode = _choice(Field(2, members["print-color-mode"]), _choices(profile)["print-color-mode"])
    if mode is None:
        return None
    documents = _ranges(members.get("document-numbers"))
    return PageOverride(_ranges(members["pages"]), mode, documents)


def _intersect(first: tuple[tuple[int, int], ...], second: tuple[tuple[int, int], ...]) -> bool:
    return any(max(low, other_low) <= min(high, other_high) for low, high in first for other_low, other_high in second)


def _overrides(field: Field, profile: PrinterProfile) -> DocumentOptions | None:
    result: list[PageOverride] = []
    for value in field.values:
        override = _override(value, profile)
        if override is None:
            return None
        if any(_intersect(override.document_numbers, prior.document_numbers) for prior in result):
            raise IPPError(0x0400, "Override document selections must not overlap")
        result.append(override)
    return DocumentOptions(overrides=tuple(result))


def _resolution(field: Field, profile: PrinterProfile) -> tuple[int, int] | None:
    value = _scalar(field, 0x32)
    if value is None:
        return None
    x, y, units = struct.unpack("!iiB", value.octets())
    if units not in (3, 4):
        return None
    factor = 1 if units == 3 else 2.54
    selected = round(x * factor), round(y * factor)
    return selected if selected in profile.resolutions else None


def _structured_template_value(name: str, field: Field, profile: PrinterProfile) -> TemplateValue | None:
    if name == "page-ranges":
        return DocumentOptions(page_ranges=_ranges(field.values))
    if name == "overrides":
        return _overrides(field, profile)
    if name == "media-col":
        return _collection_media(field, profile)
    if name == "printer-resolution":
        return _resolution(field, profile)
    return None


def _template_value(name: str, field: Field, profile: PrinterProfile) -> TemplateValue | None:
    integers = {
        "copies": (1, 99, 0x21),
        "orientation-requested": (3, 6, 0x23),
        "print-quality": (4, 4, 0x23),
        "finishings": (3, 3, 0x23),
    }
    if name in integers:
        return _integer(field, *integers[name])
    choices = _choices(profile)
    if name in choices:
        return _choice(field, choices[name])
    return _structured_template_value(name, field, profile)


JOB_TEMPLATE_ATTRIBUTES = frozenset(
    {
        "copies",
        "orientation-requested",
        "media",
        "media-col",
        "print-color-mode",
        "sides",
        "output-bin",
        "print-quality",
        "printer-resolution",
        "finishings",
        "page-ranges",
        "overrides",
        "multiple-document-handling",
    }
)


def _job_fields(request: Request) -> dict[str, Field]:
    fields = {name: field for name, field in request.fields.items() if field.group == 2}
    if JOB_TEMPLATE_ATTRIBUTES.intersection(request.fields).difference(fields):
        raise IPPError(0x0400, "Job-template attributes must appear in the job-attributes group")
    return fields


def _template(request: Request, profile: PrinterProfile) -> tuple[dict[str, TemplateValue], bytes]:
    selected: dict[str, TemplateValue] = {}
    unsupported = []
    fields = _job_fields(request)
    for name, field in fields.items():
        if name == "media" and "media-col" in fields:
            continue
        value = _template_value(name, field, profile)
        if value is None:
            unsupported.append(encode_field(name, field.values))
        else:
            selected[name] = value
    return selected, b"".join(unsupported)


def _name(request: Request, name: str, default: str) -> str:
    value = request.text(name, 0x42, default=default)
    if not value or len(value.encode("utf-8")) > 255:
        raise IPPError(0x0400, f"{name} must contain between 1 and 255 UTF-8 bytes")
    return value


def _options(selected: dict[str, TemplateValue], profile: PrinterProfile, name: str) -> JobOptions:
    media = str(selected.get("media-col", selected.get("media", profile.default_media)))
    copies = selected.get("copies", 1)
    orientation = selected.get("orientation-requested", 3)
    resolution = selected.get("printer-resolution", profile.default_resolution)
    if "print-quality" in selected:
        resolution = profile.default_resolution
    assert isinstance(copies, int) and isinstance(orientation, int) and isinstance(resolution, tuple)
    return JobOptions(
        profile.media[media],
        copies,
        str(selected.get("print-color-mode", "color" if profile.color else "monochrome")),
        orientation,
        name,
        "one-sided",
        resolution,
        next(iter(profile.sources.values())),
        next(iter(profile.media_types.values())),
        _document_options(selected),
    )


def _document_options(selected: dict[str, TemplateValue]) -> DocumentOptions:
    ranges = selected.get("page-ranges", DocumentOptions())
    overrides = selected.get("overrides", DocumentOptions())
    assert isinstance(ranges, DocumentOptions) and isinstance(overrides, DocumentOptions)
    return DocumentOptions(ranges.page_ranges, overrides.overrides)


def _accepted_defaults(options: JobOptions, media: str) -> bytes:
    assert options.orientation_requested is not None and options.resolution is not None
    assert options.color_mode is not None
    parts = [
        _encode_integer_attribute("copies", options.copies),
        _encode_enum_attribute("orientation-requested", options.orientation_requested),
        _encode_enum_attribute("print-quality", 4),
        _encode_enum_attribute("finishings", 3),
        _encode_attribute(0x32, "printer-resolution", struct.pack("!iiB", *options.resolution, 3)),
    ]
    for name, value in (
        ("media", media),
        ("print-color-mode", options.color_mode),
        ("sides", "one-sided"),
        ("output-bin", "auto"),
        ("multiple-document-handling", "separate-documents-collated-copies"),
    ):
        parts.append(_encode_text_attribute(0x44, name, value))
    return b"".join(parts)


def _accepted_template(
    request: Request, profile: PrinterProfile, options: JobOptions, selected: dict[str, TemplateValue]
) -> bytes:
    media = str(selected.get("media-col", selected.get("media", profile.default_media)))
    parts = [_accepted_defaults(options, media)]
    for name in ("media-col", "page-ranges", "overrides"):
        if name in selected:
            parts.append(encode_field(name, request.fields[name].values))
    return b"".join(parts)


def validate_job(request: Request, printer: str, *, limits: ResourceLimits = ResourceLimits()) -> ValidatedJob:
    request.printer_target()
    validate_format(request)
    fidelity = request.boolean("ipp-attribute-fidelity")
    owner = _name(request, "requesting-user-name", "anonymous")
    name = _name(request, "job-name", "AirPrint job")
    profile = printer_profile(printer)
    if not profile.accepting:
        raise IPPError(0x0506, "The Windows printer is not accepting jobs")
    selected, unsupported = _template(request, profile)
    if fidelity and unsupported:
        raise IPPError(0x040B, "Unsupported job attributes or values", b"\x05" + unsupported)
    options = _options(selected, profile, name)
    template = _accepted_template(request, profile, options, selected)
    check_budget(2 * len(template), limits.max_job_metadata_bytes, "Accepted job template")
    options = replace(options, accepted_template=template.hex())
    options.serialize(maximum=limits.max_job_metadata_bytes)
    return ValidatedJob(options, owner, name, b"\x05" + unsupported if unsupported else b"", request.user_uri)
