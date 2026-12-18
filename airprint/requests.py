"""Strict, typed IPP request attributes, including collection and multi-value syntax."""

from __future__ import annotations

import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from urllib.parse import SplitResult, urlsplit

from .ipp import AttributeReader, IPPAttribute, _encode_attribute, parse_ipp_request


class IPPError(ValueError):
    def __init__(self, status: int, message: str, unsupported: bytes = b""):
        super().__init__(message)
        self.status = status
        self.unsupported = unsupported


@dataclass(frozen=True)
class Value:
    tag: int
    data: bytes | dict[str, list[Value]] = field(repr=False)

    def octets(self) -> bytes:
        if not isinstance(self.data, bytes):
            raise ValueError("A collection is not a scalar value")
        return self.data

    def text(self) -> str:
        data = self.octets()
        if self.tag in (0x35, 0x36):
            language_length = struct.unpack("!H", data[:2])[0]
            offset = language_length + 2
            length = struct.unpack("!H", data[offset : offset + 2])[0]
            if offset + 2 + length != len(data):
                raise ValueError("Invalid language-qualified text")
            data = data[offset + 2 :]
        return data.decode("utf-8")

    def integer(self) -> int:
        return struct.unpack("!i", self.octets())[0]


@dataclass(frozen=True)
class Field:
    group: int
    values: list[Value]


def _member_complete(members: dict[str, list[Value]], member: str | None) -> None:
    if member is not None and not members[member]:
        raise ValueError("Collection member has no value")


def _new_member(members: dict[str, list[Value]], raw: bytes) -> str:
    member = raw.decode("ascii")
    if not member or member in members:
        raise ValueError("Invalid or duplicate collection member")
    members[member] = []
    return member


def _collection_attribute(attribute: IPPAttribute, group: int) -> None:
    if attribute.group != group or attribute.name:
        raise ValueError("Invalid attribute group or name in collection")


def _collection_end(raw: bytes, members: dict[str, list[Value]], member: str | None) -> None:
    if raw:
        raise ValueError("An endCollection value must be empty")
    _member_complete(members, member)


def _append_member(
    members: dict[str, list[Value]], member: str | None, attribute: IPPAttribute, attributes: Iterator[IPPAttribute]
) -> None:
    if member is None:
        raise ValueError("Collection value without member name")
    members[member].append(_value(attribute, attributes))


def _collection(attributes: Iterator[IPPAttribute], group: int) -> dict[str, list[Value]]:
    members: dict[str, list[Value]] = {}
    member: str | None = None
    for attribute in attributes:
        _collection_attribute(attribute, group)
        if attribute.tag == 0x37:
            _collection_end(attribute.value, members, member)
            return members
        if attribute.tag == 0x4A:
            _member_complete(members, member)
            member = _new_member(members, attribute.value)
        else:
            _append_member(members, member, attribute, attributes)
    raise ValueError("Unterminated IPP collection")


def _validate_scalar(tag: int, data: bytes) -> None:
    fixed = {
        0x21: (4, "integer"),
        0x23: (4, "enum"),
        0x31: (11, "dateTime"),
        0x32: (9, "resolution"),
        0x33: (8, "rangeOfInteger"),
    }.get(tag)
    if fixed is not None and len(data) != fixed[0]:
        raise ValueError(f"An IPP {fixed[1]} must contain {fixed[0]} bytes")
    if tag == 0x22 and data not in (b"\x00", b"\x01"):
        raise ValueError("Invalid IPP boolean")


_TEXT_TAGS = frozenset(range(0x41, 0x4A)) | {0x35, 0x36}


def _text_value(value: Value) -> None:
    if value.tag in _TEXT_TAGS:
        value.text()


def _value(attribute: IPPAttribute, attributes: Iterator[IPPAttribute]) -> Value:
    tag, data = attribute.tag, attribute.value
    if tag == 0x34:
        if data:
            raise ValueError("A begCollection value must be empty")
        return Value(tag, _collection(attributes, attribute.group))
    if tag in (0x37, 0x4A):
        raise ValueError("Collection syntax outside a collection")
    _validate_scalar(tag, data)
    value = Value(tag, data)
    _text_value(value)
    return value


def _new_field(fields: dict[str, Field], attribute: IPPAttribute) -> Field:
    if len(attribute.name) > 255 or attribute.name in fields:
        raise ValueError("Invalid or duplicate IPP attribute name")
    field = Field(attribute.group, [])
    fields[attribute.name] = field
    return field


def _additional_value(current: Field | None, group: int) -> Field:
    if current is None or current.group != group:
        raise ValueError("IPP additional value without an attribute")
    return current


def read_fields(reader: AttributeReader) -> dict[str, Field]:
    fields: dict[str, Field] = {}
    current: Field | None = None
    for attribute in reader:
        if attribute.name:
            current = _new_field(fields, attribute)
        else:
            current = _additional_value(current, attribute.group)
        current.values.append(_value(attribute, reader))
    if reader.document_offset is None:
        raise ValueError("Missing end-of-attributes delimiter")
    return fields


def encode_field(name: str, values: list[Value]) -> bytes:
    parts = []
    for index, value in enumerate(values):
        attribute_name = name if index == 0 else ""
        if isinstance(value.data, bytes):
            parts.append(_encode_attribute(value.tag, attribute_name, value.data))
        else:
            parts.append(_encode_attribute(0x34, attribute_name, b""))
            for member, items in value.data.items():
                parts.append(_encode_attribute(0x4A, "", member.encode("ascii")))
                parts.append(encode_field("", items))
            parts.append(_encode_attribute(0x37, "", b""))
    return b"".join(parts)


def _uri_parts(value: str) -> SplitResult:
    try:
        parsed = urlsplit(value)
        if parsed.port == 0:
            raise ValueError("URI port must be positive")
    except ValueError as error:
        raise IPPError(0x0400, "Invalid target URI") from error
    return parsed


def _uri_authority(parsed: SplitResult) -> None:
    if not parsed.hostname or any(
        (parsed.username is not None, parsed.password is not None, parsed.query, parsed.fragment)
    ):
        raise IPPError(0x0400, "Invalid target URI")


def _uri_syntax(value: str) -> None:
    if re.fullmatch(r"[A-Za-z0-9._~:/\[\]@!$&'()*+,;=%-]{1,1023}", value) is None or re.search(
        r"%(?![0-9A-Fa-f]{2})", value
    ):
        raise IPPError(0x0400, "Invalid target URI syntax or length")


def _uri(value: str) -> str:
    _uri_syntax(value)
    parsed = _uri_parts(value)
    if parsed.scheme not in ("ipp", "ipps"):
        raise IPPError(0x040C, "Only the ipp URI scheme and its secure ipps variant are supported")
    _uri_authority(parsed)
    return parsed.path


def _request_groups(fields: dict[str, Field], operation: int) -> None:
    groups = {field.group for field in fields.values()}
    if not groups.issubset({1, 2}):
        raise IPPError(0x0400, "Invalid request attribute group")
    if 2 in groups and operation not in (2, 4, 5):
        raise IPPError(0x0400, "This operation does not accept job-template attributes")


def _user_uri(request: Request) -> str | None:
    if "requesting-user-uri" not in request.fields:
        return None
    value = request.text("requesting-user-uri", 0x45)
    _uri_syntax(value)
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", value) is None:
        raise IPPError(0x0400, "requesting-user-uri must be an absolute URI")
    return value


def _request_order(fields: dict[str, Field]) -> None:
    groups = [field.group for field in fields.values()]
    if groups != sorted(groups):
        raise IPPError(0x0400, "Operation attributes must precede job-template attributes")


def _request_document(operation: int, document: bytes) -> None:
    if operation not in (2, 6) and document:
        raise IPPError(0x0400, "Only Print-Job and Send-Document accept document data")


def _natural_language(language: str) -> None:
    if len(language) > 63 or re.fullmatch(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*", language) is None:
        raise IPPError(0x0400, "Invalid natural language")


def _job_uri_id(path: str) -> int:
    match = re.fullmatch(r"/ipp/print/job/([0-9]+)", path)
    if match is None:
        raise IPPError(0x0406, "Unknown job URI")
    return int(match.group(1))


@dataclass(frozen=True)
class Request:
    raw: bytes = field(repr=False)
    operation: int
    id: int
    major: int
    minor: int
    fields: dict[str, Field]
    document: bytes = field(repr=False)
    user_uri: str | None = None

    @classmethod
    def parse(cls, raw: bytes) -> Request:
        _, operation, identifier, major, minor = parse_ipp_request(raw)
        if (major, minor) not in ((1, 1), (2, 0)):
            raise IPPError(0x0503, "Unsupported IPP version")
        if identifier <= 0:
            raise IPPError(0x0400, "The request ID must be positive")
        if raw[8:9] != b"\x01":
            raise IPPError(0x0400, "The first group must contain operation attributes")
        reader = AttributeReader(raw, strict=True)
        fields = read_fields(reader)
        _request_groups(fields, operation)
        _request_order(fields)
        request = cls(raw, operation, identifier, major, minor, fields, raw[reader.document_offset :])
        request._required_attributes()
        _request_document(operation, request.document)
        return replace(request, user_uri=_user_uri(request))

    def _required_attributes(self) -> None:
        if list(self.fields)[:2] != ["attributes-charset", "attributes-natural-language"]:
            raise IPPError(0x0400, "Charset and natural language must be the first two attributes")
        if self.text("attributes-charset", 0x47).lower() != "utf-8":
            raise IPPError(0x040D, "Only UTF-8 is supported")
        _natural_language(self.text("attributes-natural-language", 0x48))

    def values(self, name: str, tag: int, *, group: int = 1) -> list[Value]:
        field = self.fields.get(name)
        if field is None:
            return []
        tags = {tag, {0x41: 0x35, 0x42: 0x36}.get(tag, tag)}
        if field.group != group or any(value.tag not in tags for value in field.values):
            raise IPPError(0x0400, f"Invalid type or group for {name}")
        return field.values

    def text(self, name: str, tag: int = 0x44, *, default: str | None = None) -> str:
        values = self.values(name, tag)
        if not values and default is not None:
            return default
        if len(values) != 1:
            raise IPPError(0x0400, f"Expected one {name} value")
        return values[0].text()

    def integer(self, name: str, *, default: int | None = None) -> int:
        values = self.values(name, 0x21)
        if not values and default is not None:
            return default
        if len(values) != 1:
            raise IPPError(0x0400, f"Expected one {name} integer")
        return values[0].integer()

    def boolean(self, name: str, *, default: bool = False) -> bool:
        values = self.values(name, 0x22)
        if not values:
            return default
        if len(values) != 1:
            raise IPPError(0x0400, f"Expected one {name} boolean")
        return values[0].octets() == b"\x01"

    def printer_target(self) -> None:
        if "job-uri" in self.fields or "job-id" in self.fields:
            raise IPPError(0x0400, "A printer operation cannot target a job")
        if _uri(self.text("printer-uri", 0x45)) != "/ipp/print":
            raise IPPError(0x0406, "Unknown printer URI")

    def job_target(self) -> int:
        if "job-uri" in self.fields:
            identifier = self._job_uri()
        else:
            if _uri(self.text("printer-uri", 0x45)) != "/ipp/print":
                raise IPPError(0x0406, "Unknown printer URI")
            identifier = self.integer("job-id")
        if not 0 < identifier <= 2**31 - 1:
            raise IPPError(0x0400, "The job ID must be a positive IPP integer")
        return identifier

    def _job_uri(self) -> int:
        if "printer-uri" in self.fields or "job-id" in self.fields:
            raise IPPError(0x0400, "Use job-uri or printer-uri plus job-id, not both")
        return _job_uri_id(_uri(self.text("job-uri", 0x45)))

    def requested_attributes(self, *, default: set[str] | None = None) -> set[str] | None:
        values = self.values("requested-attributes", 0x44)
        requested = {value.text() for value in values}
        if not requested:
            return default
        if "all" in requested:
            return None
        return requested
