"""AirPrint ipp behavior."""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone

from .settings import (
    IPP_TAG_BEG_COLLECTION,
    IPP_TAG_BOOLEAN,
    IPP_TAG_CHARSET,
    IPP_TAG_END,
    IPP_TAG_END_COLLECTION,
    IPP_TAG_ENUM,
    IPP_TAG_INTEGER,
    IPP_TAG_KEYWORD,
    IPP_TAG_LANGUAGE,
    IPP_TAG_MEMBER_ATTR_NAME,
    IPP_TAG_MIMETYPE,
    IPP_TAG_NAME,
    IPP_TAG_OPERATION,
    IPP_TAG_RANGE,
    IPP_TAG_TEXT,
    IPP_TAG_URI,
    IPP_TAG_URISCHEME,
    logger,
)


def _encode_attribute(
    value_tag: int,
    name: str,
    value: bytes,
) -> bytes:
    """Encode a single IPP attribute into its binary wire format."""
    name_bytes = name.encode("ascii")
    return (
        struct.pack("!B", value_tag)
        + struct.pack("!H", len(name_bytes))
        + name_bytes
        + struct.pack("!H", len(value))
        + value
    )


def _encode_text_attribute(
    value_tag: int,
    name: str,
    text: str,
) -> bytes:
    """Convenience wrapper for text-valued attributes."""
    return _encode_attribute(value_tag, name, text.encode("utf-8"))


def _encode_integer_attribute(name: str, value: int) -> bytes:
    """Encode a 32-bit signed integer attribute."""
    return _encode_attribute(IPP_TAG_INTEGER, name, struct.pack("!i", value))


def _encode_boolean_attribute(name: str, value: bool) -> bytes:
    """Encode a boolean attribute."""
    return _encode_attribute(IPP_TAG_BOOLEAN, name, struct.pack("!B", int(value)))


def _encode_enum_attribute(name: str, value: int) -> bytes:
    """Encode an enum (32-bit) attribute."""
    return _encode_attribute(IPP_TAG_ENUM, name, struct.pack("!i", value))


def _encode_range_attribute(name: str, lower: int, upper: int) -> bytes:
    """Encode a rangeOfInteger attribute."""
    return _encode_attribute(IPP_TAG_RANGE, name, struct.pack("!ii", lower, upper))


def _encode_date_time(name: str, value: float | None) -> bytes:
    if value is None:
        return _encode_attribute(0x13, name, b"")
    date = datetime.fromtimestamp(value, tz=timezone.utc)
    return _encode_attribute(
        0x31,
        name,
        struct.pack(
            "!HBBBBBBcBB",
            date.year,
            date.month,
            date.day,
            date.hour,
            date.minute,
            date.second,
            date.microsecond // 100000,
            b"+",
            0,
            0,
        ),
    )


def _encode_additional_value(value_tag: int, value: bytes) -> bytes:
    """
    Encode an *additional value* for a multi-valued attribute.

    Per RFC 8011 §3.1.4 the name-length is 0 and no name follows.
    """
    return _encode_attribute(value_tag, "", value)


def _encode_beg_collection(name: str = "") -> bytes:
    """
    Encode a ``begCollection`` (0x34) tag per RFC 8010 §3.1.6.

    *name* is non-empty for the first value of a collection attribute and empty
    for additional values in a ``1setOf collection`` or nested collections.
    """
    return _encode_attribute(IPP_TAG_BEG_COLLECTION, name, b"")


def _encode_end_collection() -> bytes:
    """Encode an ``endCollection`` (0x37) tag per RFC 8010 §3.1.6."""
    return _encode_attribute(IPP_TAG_END_COLLECTION, "", b"")


def _encode_member_name(member_name: str) -> bytes:
    """Encode a ``memberAttrName`` (0x4A) tag inside a collection."""
    return _encode_attribute(IPP_TAG_MEMBER_ATTR_NAME, "", member_name.encode("ascii"))


def _encode_member_integer(member_name: str, value: int) -> bytes:
    """Encode a 32-bit integer member attribute inside an IPP collection."""
    return _encode_member_name(member_name) + _encode_additional_value(IPP_TAG_INTEGER, struct.pack("!i", value))


def _encode_member_keyword(member_name: str, keyword: str) -> bytes:
    """Encode a keyword member attribute inside an IPP collection."""
    return _encode_member_name(member_name) + _encode_additional_value(IPP_TAG_KEYWORD, keyword.encode("ascii"))


def _encode_media_size_member(w_mm: float, h_mm: float) -> bytes:
    """Encode a nested ``media-size`` collection member with dimensions in 1/100 mm."""
    x_dim = int(round(w_mm * 100))
    y_dim = int(round(h_mm * 100))
    return (
        _encode_member_name("media-size")
        + _encode_beg_collection("")
        + _encode_member_integer("x-dimension", x_dim)
        + _encode_member_integer("y-dimension", y_dim)
        + _encode_end_collection()
    )


def _encode_media_col_entry(
    attr_name: str,
    w_mm: float,
    h_mm: float,
    margin_hmm: int | tuple[int, int, int, int] = 423,
    media_source: str = "main",
    media_type: str = "stationery",
) -> bytes:
    """
    Encode a ``media-col`` collection value (used for ``media-col-default``,
    ``media-col-ready``, and ``media-col-database`` entries).
    """
    bottom, left, right, top = (margin_hmm,) * 4 if isinstance(margin_hmm, int) else margin_hmm
    return (
        _encode_beg_collection(attr_name)
        + _encode_media_size_member(w_mm, h_mm)
        + _encode_member_integer("media-bottom-margin", bottom)
        + _encode_member_integer("media-left-margin", left)
        + _encode_member_integer("media-right-margin", right)
        + _encode_member_integer("media-top-margin", top)
        + _encode_member_keyword("media-source", media_source)
        + _encode_member_keyword("media-type", media_type)
        + _encode_end_collection()
    )


def build_ipp_response(
    request_id: int,
    status_code: int,
    extra_groups: bytes = b"",
    version_major: int = 2,
    version_minor: int = 0,
) -> bytes:
    """
    Assemble a minimal valid IPP response.

    Parameters
    ----------
    request_id : int
        Must echo the ``request-id`` from the client's request.
    status_code : int
        IPP status-code (``0x0000`` = successful-ok).
    extra_groups : bytes
        Pre-encoded attribute groups to append between the mandatory
        operation-attributes group and the end-of-attributes tag.
    version_major : int
        IPP major version — should echo the client's request version.
    version_minor : int
        IPP minor version — should echo the client's request version.
    """
    # ---- header (8 bytes) ----
    # Per RFC 8011 §4.1.8, the response version MUST match the request.
    header = struct.pack(
        "!BBHi",
        version_major,
        version_minor,
        status_code,
        request_id,
    )

    # ---- mandatory operation attributes group ----
    body = struct.pack("!B", IPP_TAG_OPERATION)
    body += _encode_text_attribute(IPP_TAG_CHARSET, "attributes-charset", "utf-8")
    body += _encode_text_attribute(IPP_TAG_LANGUAGE, "attributes-natural-language", "en-us")

    # ---- optional extra attribute groups ----
    body += extra_groups

    # ---- end of attributes ----
    body += struct.pack("!B", IPP_TAG_END)

    return header + body


def parse_ipp_request(raw: bytes) -> tuple[int, int, int, int, int]:
    """
    Parse the 8-byte IPP header.

    Returns ``(version_major, version_minor, operation_id, request_id)``.
    The combined version is also returned for back-compat logging.
    Returns a 5-tuple: ``(version_combined, op_id, req_id, ver_major, ver_minor)``.
    """
    if len(raw) < 8:
        raise ValueError("IPP payload too short (< 8 bytes)")
    ver_major, ver_minor, op_id, req_id = struct.unpack("!BBHi", raw[:8])
    return (ver_major << 8 | ver_minor), op_id, req_id, ver_major, ver_minor


@dataclass(frozen=True)
class IPPAttribute:
    tag: int
    name: str
    value: bytes
    group: int = 0


class AttributeReader(Iterator[IPPAttribute]):
    """Walk length-prefixed attributes, never mistaking a value byte for a delimiter."""

    def __init__(self, data: bytes, *, strict: bool = False):
        self.data = data
        self.offset = 8
        self.limit = len(data)
        self.document_offset: int | None = None
        self.group = 0
        self.strict = strict

    def _take(self, size: int) -> bytes:
        end = self.offset + size
        if end > self.limit:
            self.limit = self.offset
            if self.strict:
                raise ValueError("Truncated IPP attribute")
            raise StopIteration
        value = self.data[self.offset : end]
        self.offset = end
        return value

    def _value(self) -> bytes:
        size = struct.unpack("!h", self._take(2))[0]
        if size < 0:
            if self.strict:
                raise ValueError("Negative IPP attribute length")
            raise StopIteration
        return self._take(size)

    def __next__(self) -> IPPAttribute:
        while self.offset < self.limit:
            tag = self._take(1)[0]
            if tag == IPP_TAG_END:
                self.document_offset = self.offset
                self.limit = self.offset
                break
            if tag > 0x0F:
                name = self._value().decode("ascii", errors="strict" if self.strict else "replace")
                return IPPAttribute(tag, name, self._value(), self.group)
            self.group = tag
        raise StopIteration


def extract_document_data(raw: bytes) -> bytes:
    """Return bytes after the structured end-of-attributes delimiter."""
    reader = AttributeReader(raw)
    for _ in reader:
        pass
    if reader.document_offset is None:
        logger.warning("Structured IPP parse did not find end-of-attributes tag")
        return b""
    return raw[reader.document_offset :]


IPP_MEDIA_SIZES: dict[str, tuple[float, float]] = {
    # ISO A-series
    "iso_a3_297x420mm": (297.0, 420.0),
    "iso_a4_210x297mm": (210.0, 297.0),
    "iso_a5_148x210mm": (148.0, 210.0),
    "iso_a6_105x148mm": (105.0, 148.0),
    "iso_a7_74x105mm": (74.0, 105.0),
    "iso_a8_52x74mm": (52.0, 74.0),
    # ISO B-series
    "iso_b5_176x250mm": (176.0, 250.0),
    "iso_b6_125x176mm": (125.0, 176.0),
    # ISO C-series (envelopes)
    "iso_c5_162x229mm": (162.0, 229.0),
    "iso_c6_114x162mm": (114.0, 162.0),
    # ISO DL envelope
    "iso_dl_110x220mm": (110.0, 220.0),
    # North American sizes
    "na_letter_8.5x11in": (215.9, 279.4),
    "na_legal_8.5x14in": (215.9, 355.6),
    "na_executive_7.25x10.5in": (184.15, 266.7),
    "na_invoice_5.5x8.5in": (139.7, 215.9),
    # Common label / receipt sizes
    "na_index-4x6_4x6in": (101.6, 152.4),
    "om_small-photo_100x150mm": (100.0, 150.0),
    "om_100x150mm_100x150mm": (100.0, 150.0),
    "custom_4x6in_4x6in": (101.6, 152.4),
}


_TEXT_TAGS = frozenset(
    {
        IPP_TAG_TEXT,
        IPP_TAG_NAME,
        IPP_TAG_KEYWORD,
        IPP_TAG_URI,
        IPP_TAG_URISCHEME,
        IPP_TAG_CHARSET,
        IPP_TAG_LANGUAGE,
        IPP_TAG_MIMETYPE,
    }
)
_MEDIA_ALIASES = {"media-size-name": "media"}
_ORDERED_MEDIA = tuple(sorted(IPP_MEDIA_SIZES, key=len, reverse=True))


def _named_attributes(reader: AttributeReader) -> Iterator[tuple[str, IPPAttribute]]:
    member = ""
    for attribute in reader:
        if attribute.tag == IPP_TAG_MEMBER_ATTR_NAME:
            member = attribute.value.decode("ascii", errors="replace")
            continue
        yield attribute.name or member, attribute


def _job_option(attribute: IPPAttribute, name: str) -> tuple[str, str] | None:
    if attribute.tag in _TEXT_TAGS:
        return _MEDIA_ALIASES.get(name, name), attribute.value.decode("utf-8", errors="replace")
    if attribute.tag in (IPP_TAG_INTEGER, IPP_TAG_ENUM) and len(attribute.value) == 4:
        return name, str(struct.unpack("!i", attribute.value)[0])
    return None


def _decoded_job_attributes(reader: AttributeReader) -> dict[str, str]:
    return dict(
        option
        for name, attribute in _named_attributes(reader)
        if name and (option := _job_option(attribute, name)) is not None
    )


def _media_in_header(header: bytes) -> str | None:
    return next((keyword for keyword in _ORDERED_MEDIA if keyword.encode("ascii") in header), None)


def extract_ipp_job_attributes(raw: bytes) -> dict[str, str]:
    """Read scalar and collection-member job options, retaining legacy media discovery."""
    reader = AttributeReader(raw)
    attrs = _decoded_job_attributes(reader)
    if "media" not in attrs:
        media = _media_in_header(raw[: reader.offset])
        if media is not None:
            attrs["media"] = media
    logger.info("Parsed IPP job attributes: %s", attrs)
    return attrs
