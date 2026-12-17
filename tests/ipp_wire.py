"""Independent RFC 8010 response reader for protocol-conformance assertions."""

import io
import struct
from typing import TypeAlias

Value: TypeAlias = int | bool | str | tuple[int, int] | dict[str, tuple[int, "Value"]]


def _read(stream, size):
    value = stream.read(size)
    assert len(value) == size, "Truncated IPP response"
    return value


def _field(stream):
    return _read(stream, struct.unpack("!H", _read(stream, 2))[0])


def _value(stream, tag, raw):
    if tag in (0x21, 0x23):
        return struct.unpack("!i", raw)[0]
    if tag == 0x22:
        assert raw in (b"\x00", b"\x01")
        return raw == b"\x01"
    if tag == 0x33:
        return struct.unpack("!ii", raw)
    if tag == 0x34:
        assert raw == b""
        return _collection(stream)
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
            continue
        assert member is not None
        assert member not in members
        members[member] = tag, _value(stream, tag, raw)


def response_groups(packet):
    stream = io.BytesIO(packet)
    header = struct.unpack("!BBHi", _read(stream, 8))
    groups: dict[int, dict[str, tuple[int, list[Value]]]] = {}
    current: dict[str, tuple[int, list[Value]]] | None = None
    name = None
    while True:
        tag = _read(stream, 1)[0]
        if tag == 0x03:
            assert stream.read() == b"", "Unexpected bytes after IPP attributes"
            return header, groups
        if tag < 0x10:
            current = groups.setdefault(tag, {})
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
