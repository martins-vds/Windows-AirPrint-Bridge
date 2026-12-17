"""Malformed requests produce actionable, correlated diagnostics, not generic failures."""

import struct

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_behavior import endpoint as endpoint
from tests.test_ipp_behavior import request_finished as request_finished
from tests.test_ipp_conformance import attribute, packet


def first_group(raw, group):
    return raw[:8] + bytes([group]) + raw[9:]


@pytest.mark.parametrize(
    "raw,status,explanation",
    [
        (packet(4, request_id=8642, version=(3, 0)), 0x0503, "version"),
        (packet(4, request_id=0), 0x0400, "positive"),
        (first_group(packet(4, request_id=8642), 2), 0x0400, "first group"),
        (
            packet(4, request_id=8642).replace(b"utf-8", b"utf-7"),
            0x040D,
            "utf-8",
        ),
        (
            packet(4, request_id=8642).replace(
                attribute("attributes-charset", "utf-8", 0x47),
                attribute("attributes-charset", "utf-8", 0x49),
            ),
            0x0400,
            "attributes-charset",
        ),
        (
            packet(10, request_id=8642, job_attributes=(("copies", 1, 0x21),)),
            0x0400,
            "job-template",
        ),
        (
            packet(4, request_id=8642)[:-1] + b"\x04" + attribute("copies", 1, 0x21) + b"\x03",
            0x0400,
            "group",
        ),
        (
            packet(4, request_id=8642, job_attributes=(("copies", 1, 0x21),))[:-1]
            + b"\x01"
            + attribute("job-name", "Late operation attribute", 0x42)
            + b"\x03",
            0x0400,
            "precede",
        ),
        (packet(4, request_id=8642, printer_uri="ipp://user@localhost/ipp/print"), 0x0400, "target uri"),
        (packet(4, request_id=8642, printer_uri="ipp://localhost:70000/ipp/print"), 0x0400, "target uri"),
        (packet(4, request_id=8642, printer_uri="ipp://local host/ipp/print"), 0x0400, "syntax"),
        (packet(4, request_id=8642, printer_uri="https://localhost/ipp/print"), 0x040C, "ipp uri scheme"),
        (packet(4, request_id=8642, printer_uri="ipp://localhost/unknown"), 0x0406, "printer uri"),
        (
            packet(4, request_id=8642, operation_attributes=(("job-id", 1, 0x21),)),
            0x0400,
            "cannot target a job",
        ),
        (
            packet(4, request_id=8642, job_attributes=(("orientation-requested", b"\x01", 0x23),)),
            0x0400,
            "enum",
        ),
        (
            packet(4, request_id=8642, operation_attributes=(("job-name", b"\x00\x02en\x00\x03x", 0x36),)),
            0x0400,
            "language-qualified",
        ),
        (
            packet(4, request_id=8642)[:-1] + attribute("client-setting", b"truncate me", 0x44)[:-3],
            0x0400,
            "truncated",
        ),
        (
            struct.pack("!BBHi", 1, 1, 4, 8642)
            + b"\x01"
            + attribute("attributes-natural-language", "en-us", 0x48)
            + attribute("attributes-charset", "utf-8", 0x47)
            + attribute("printer-uri", "ipp://localhost/ipp/print", 0x45)
            + b"\x03",
            0x0400,
            "first two",
        ),
    ],
)
def test_request_rejection_explains_the_wire_error_and_preserves_correlation(
    endpoint, caplog, raw, status, explanation
):
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == status
    identifier = str(struct.unpack("!i", raw[4:8])[0])
    assert any(
        record.levelname == "WARNING"
        and identifier in record.getMessage()
        and explanation in record.getMessage().casefold()
        for record in caplog.records
    )


def test_the_first_positive_request_id_is_accepted_and_echoed(endpoint):
    header, _ = response_groups(_post(endpoint, packet(10, request_id=1)))
    assert header == (1, 1, 0, 1)
