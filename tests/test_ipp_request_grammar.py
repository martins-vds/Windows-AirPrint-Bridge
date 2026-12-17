"""Wire grammar errors remain distinguishable from unsupported, well-formed settings."""

import struct

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_behavior import endpoint as endpoint
from tests.test_ipp_behavior import request_finished as request_finished
from tests.test_ipp_conformance import attribute, media_collection, packet


@pytest.mark.parametrize(
    "fields,explanation",
    [
        ((("media-col", b"not-empty", 0x34),) + media_collection(21000, 29700)[1:], "empty"),
        ((("outside-collection", b"", 0x37),), "collection"),
        ((("outside-collection", "media-size", 0x4A),), "collection"),
        ((("job-name", "First", 0x42), ("job-name", "Second", 0x42)), "duplicate"),
    ],
)
def test_malformed_collection_and_duplicate_field_syntax_is_explained_as_a_bad_request(
    endpoint, caplog, fields, explanation
):
    header, _ = response_groups(_post(endpoint, packet(4, job_attributes=fields)))
    assert header[2] == 0x0400
    assert any(
        record.levelname == "WARNING" and explanation in record.getMessage().casefold() for record in caplog.records
    )


def test_an_additional_value_cannot_precede_its_named_attribute(endpoint, caplog):
    raw = packet(4)
    raw = raw[:9] + attribute("", "orphan value", 0x44) + raw[9:]
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == 0x0400
    assert any("additional" in record.getMessage().casefold() for record in caplog.records)


def test_an_additional_value_cannot_continue_an_attribute_from_another_group(endpoint):
    raw = packet(4, operation_attributes=(("client-note", "First", 0x41),))[:-1]
    raw += b"\x02" + attribute("", "Other group", 0x41) + b"\x03"
    assert response_groups(_post(endpoint, raw))[0][2] == 0x0400


def test_a_print_request_without_the_end_delimiter_is_not_mistaken_for_an_unknown_document_format(endpoint, caplog):
    header, _ = response_groups(_post(endpoint, packet(2)[:-1]))
    assert header[2] == 0x0400
    assert any("end-of-attributes" in record.getMessage().casefold() for record in caplog.records)


def test_non_ascii_attribute_names_are_bad_requests_not_response_encoding_failures(endpoint):
    raw = packet(4)[:-1] + b"\x02\x44\x00\x01\xff\x00\x01x\x03"
    assert response_groups(_post(endpoint, raw))[0][2] == 0x0400


@pytest.mark.parametrize(
    "operation_attributes,job_attributes",
    [
        ((("document-format", b"\xff", 0x49),), ()),
        ((), (("orientation-requested", b"\x00", 0x23),)),
    ],
)
def test_malformed_typed_values_fail_during_request_parsing_not_during_operation_execution(
    endpoint, operation_attributes, job_attributes
):
    header, _ = response_groups(
        _post(endpoint, packet(4, operation_attributes=operation_attributes, job_attributes=job_attributes))
    )
    assert header[2] == 0x0400


@pytest.mark.parametrize("length,status", [(255, 1), (256, 0x0400)])
def test_well_formed_unknown_attribute_names_are_unsupported_but_oversized_names_are_malformed(
    endpoint, length, status
):
    name = "x" * length
    header, groups = response_groups(_post(endpoint, packet(4, job_attributes=((name, "unknown setting", 0x44),))))
    assert header[2] == status
    if status == 1:
        assert groups[5][name] == (0x44, ["unknown setting"])


def test_language_qualified_text_in_an_unknown_setting_remains_well_formed_and_is_returned_to_the_client(endpoint):
    text = "Explanatory client text " * 7
    data = text.encode("utf-8")
    qualified = b"\x00\x02en" + struct.pack("!H", len(data)) + data
    header, groups = response_groups(_post(endpoint, packet(4, job_attributes=(("vendor-note", qualified, 0x35),))))
    assert header[2] == 1
    assert groups[5]["vendor-note"] == (0x35, [text])


@pytest.mark.parametrize(
    "uri",
    ["IPP://LOCALHOST:631/ipp/print", "ipp://[::1]:631/ipp/print", "ipp://printer%2Dname/ipp/print"],
)
def test_valid_uri_case_ipv6_literals_and_percent_escapes_are_not_rejected_as_malformed(endpoint, uri):
    header, _ = response_groups(_post(endpoint, packet(10, printer_uri=uri)))
    assert header[2] == 0
