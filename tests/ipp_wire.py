"""Independent RFC 8010 response reader for protocol-conformance assertions."""

import io
import struct
from datetime import datetime, timedelta, timezone
from typing import TypeAlias

Value: TypeAlias = (
    int
    | bool
    | str
    | bytes
    | datetime
    | None
    | tuple[int, int]
    | tuple[int, int, int]
    | list["Value"]
    | dict[str, tuple[int, "Value"]]
)


def _read(stream, size):
    value = stream.read(size)
    assert len(value) == size, "Truncated IPP response"
    return value


def _field(stream):
    return _read(stream, struct.unpack("!H", _read(stream, 2))[0])


def _value(stream, tag, raw):
    if 0x10 <= tag < 0x20:
        assert raw == b""
        return None
    if tag in (0x21, 0x23):
        return struct.unpack("!i", raw)[0]
    if tag == 0x22:
        assert raw in (b"\x00", b"\x01")
        return raw == b"\x01"
    if tag == 0x33:
        return struct.unpack("!ii", raw)
    if tag == 0x30:
        return raw
    if tag == 0x31:
        assert len(raw) == 11 and raw[8] in b"+-"
        offset = timedelta(hours=raw[9], minutes=raw[10])
        zone = timezone(offset if raw[8] == ord("+") else -offset)
        return datetime(
            int.from_bytes(raw[:2], "big"), raw[2], raw[3], raw[4], raw[5], raw[6], raw[7] * 100000, tzinfo=zone
        )
    if tag == 0x32:
        return struct.unpack("!iiB", raw)
    if tag == 0x34:
        assert raw == b""
        return _collection(stream)
    if tag in (0x35, 0x36):
        qualified = io.BytesIO(raw)
        _field(qualified).decode("ascii")
        text = _field(qualified).decode("utf-8")
        assert qualified.read() == b""
        return text
    return raw.decode("utf-8")


def _collection(stream):
    members: dict[str, tuple[int, Value]] = {}
    member = None
    while True:
        tag = _read(stream, 1)[0]
        assert _field(stream) == b"", "Collection fields have no attribute name"
        raw = _field(stream)
        if tag == 0x37:
            assert raw == b""
            return members
        if tag == 0x4A:
            member = raw.decode("ascii")
            assert member not in members
            continue
        assert member is not None
        value = _value(stream, tag, raw)
        if member in members:
            previous_tag, previous = members[member]
            assert previous_tag == tag
            values: list[Value] = previous if isinstance(previous, list) else [previous]
            values.append(value)
            members[member] = tag, values
        else:
            members[member] = tag, value


def response_sequence(packet):
    stream = io.BytesIO(packet)
    header = struct.unpack("!BBHi", _read(stream, 8))
    groups: list[tuple[int, dict[str, tuple[int, list[Value]]]]] = []
    current: dict[str, tuple[int, list[Value]]] | None = None
    name = None
    while True:
        tag = _read(stream, 1)[0]
        if tag == 0x03:
            assert stream.read() == b"", "Unexpected bytes after IPP attributes"
            return header, groups
        if tag < 0x10:
            current = {}
            groups.append((tag, current))
            name = None
            continue
        assert current is not None, "IPP value without an attribute group"
        field = _field(stream).decode("ascii")
        if field:
            name = field
            assert name not in current
            current[name] = tag, []
        assert name is not None and current is not None
        assert current[name][0] == tag
        raw = _field(stream)
        current[name][1].append(_value(stream, tag, raw))


def response_groups(packet):
    header, sequence = response_sequence(packet)
    groups = {}
    for tag, attributes in sequence:
        assert tag not in groups, "Use response_sequence for repeated attribute groups"
        groups[tag] = attributes
    return header, groups
