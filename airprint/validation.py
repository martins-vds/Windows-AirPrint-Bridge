"""Shared Print-Job and Validate-Job policy, without creating or spooling a job."""

from __future__ import annotations

from dataclasses import dataclass

from .device import PrinterProfile, printer_profile
from .jobs import JobOptions
from .printers import _paper_sizes_match
from .raster import detect_file_type
from .requests import Field, IPPError, Request, Value, encode_field

DOCUMENT_FORMATS = (
    "application/pdf",
    "image/urf",
    "image/jpeg",
    "image/png",
    "image/pwg-raster",
    "application/octet-stream",
)


@dataclass(frozen=True)
class ValidatedJob:
    options: JobOptions
    owner: str
    name: str
    unsupported: bytes


def _document_format(request: Request, mime: str) -> None:
    if not request.document:
        raise IPPError(0x0400, "Print-Job requires document data")
    _, detected = detect_file_type(request.document)
    if detected == "application/octet-stream":
        raise IPPError(0x040A, "The document format cannot be detected")
    if mime not in ("application/octet-stream", detected):
        raise IPPError(0x0411, "The document does not match document-format")


def _format(request: Request) -> None:
    if request.text("compression", default="none") != "none":
        raise IPPError(0x040F, "Compressed IPP requests are not supported")
    mime = request.text("document-format", 0x49, default="application/pdf").lower()
    if mime not in DOCUMENT_FORMATS:
        raise IPPError(0x040A, "Unsupported document format")
    if request.operation == 2:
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


def _collection_media(field: Field, profile: PrinterProfile) -> str | None:
    collection = _one_collection(field.values, {"media-size"})
    if collection is None:
        return None
    members = _one_collection(collection["media-size"], {"x-dimension", "y-dimension"})
    if members is None:
        return None
    return _matching_media(members, profile)


def _choices(profile: PrinterProfile) -> dict[str, tuple[str, ...]]:
    return {
        "media": tuple(profile.media),
        "sides": ("one-sided",),
        "print-color-mode": ("monochrome", "color") if profile.color else ("monochrome",),
    }


def _template_value(name: str, field: Field, profile: PrinterProfile) -> str | int | None:
    if name == "media-col":
        return _collection_media(field, profile)
    integers = {"copies": (1, 99, 0x21), "orientation-requested": (3, 6, 0x23)}
    if name in integers:
        return _integer(field, *integers[name])
    choices = _choices(profile)
    if name in choices:
        return _choice(field, choices[name])
    return None


_TEMPLATE_NAMES = frozenset({"copies", "orientation-requested", "media", "media-col", "print-color-mode", "sides"})


def _job_fields(request: Request) -> dict[str, Field]:
    fields = {name: field for name, field in request.fields.items() if field.group == 2}
    if _TEMPLATE_NAMES.intersection(request.fields).difference(fields):
        raise IPPError(0x0400, "Job-template attributes must appear in the job-attributes group")
    return fields


def _template(request: Request, profile: PrinterProfile) -> tuple[dict[str, str | int], bytes]:
    selected: dict[str, str | int] = {}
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


def _options(selected: dict[str, str | int], profile: PrinterProfile, name: str) -> JobOptions:
    media = str(selected.get("media-col", selected.get("media", profile.default_media)))
    return JobOptions(
        profile.media[media],
        int(selected.get("copies", 1)),
        str(selected.get("print-color-mode", "color" if profile.color else "monochrome")),
        int(selected.get("orientation-requested", 3)),
        name,
        "one-sided",
    )


def validate_job(request: Request, printer: str) -> ValidatedJob:
    request.printer_target()
    _format(request)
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
    return ValidatedJob(options, owner, name, b"\x05" + unsupported if unsupported else b"")
