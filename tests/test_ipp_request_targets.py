"""Malformed targets are client errors rather than internal failures."""

import struct

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_behavior import endpoint as endpoint
from tests.test_ipp_behavior import request_finished as request_finished
from tests.test_ipp_conformance import PRINTER_URI, attribute, packet


@pytest.mark.parametrize(
    "uri",
    [
        "ipp://@localhost/ipp/print",
        "ipp://local host/ipp/print",
        "ipp://local\nhost/ipp/print",
        "ipp://local\x7fhost/ipp/print",
        "ipp://caf\u00e9.local/ipp/print",
        "ipp://local<host/ipp/print",
        "ipp://local%zzhost/ipp/print",
        "ipp://localhost/ipp/print?",
        "ipp://localhost/ipp/print#",
        "ipp://localhost:0/ipp/print",
    ],
)
def test_invalid_uri_characters_and_user_information_are_not_normalized_into_a_valid_target(endpoint, uri):
    header, _ = response_groups(_post(endpoint, packet(10, printer_uri=uri)))
    assert header[2] == 0x0400


def test_an_overlong_job_uri_is_a_client_error_not_an_internal_integer_conversion_failure(endpoint):
    header, _ = response_groups(
        _post(
            endpoint,
            packet(
                9,
                printer_uri=None,
                operation_attributes=(("job-uri", "ipp://localhost/ipp/print/job/" + "9" * 5000, 0x45),),
            ),
        )
    )
    assert header[2] == 0x0400


def test_negative_get_jobs_limits_are_not_treated_as_unsigned_limits(endpoint):
    header, _ = response_groups(_post(endpoint, packet(10, operation_attributes=(("limit", -1, 0x21),))))
    assert header[2] == 0x0400


@pytest.mark.parametrize("length,status", [(1023, 0x0406), (1024, 0x0400)])
def test_uri_length_limit_does_not_reject_the_maximum_valid_length(endpoint, length, status):
    root = "ipp://localhost/ipp/print/job/"
    uri = root + "0" * (length - len(root) - 1) + "1"
    header, _ = response_groups(
        _post(endpoint, packet(9, printer_uri=None, operation_attributes=(("job-uri", uri, 0x45),)))
    )
    assert header[2] == status


@pytest.mark.parametrize(
    "printer_uri,attributes,status,diagnostic",
    [
        (None, (("job-uri", "ipp://localhost/ipp/print/job/not-a-number", 0x45),), 0x0406, "job"),
        ("ipp://localhost/other-printer", (("job-id", 1, 0x21),), 0x0406, "printer"),
        (None, (("job-uri", "ipp://localhost/ipp/print/job/0", 0x45),), 0x0400, "job"),
        (None, (("job-uri", "ipp://localhost/ipp/print/job/2147483648", 0x45),), 0x0400, "job"),
        (None, (("job-uri", "ipp://localhost/ipp/print/job/2147483649", 0x45),), 0x0400, "job"),
        (None, (("job-uri", "ipp://localhost/ipp/print/job/2147483647", 0x45),), 0x0406, None),
        (None, (("job-id", 1, 0x21), ("job-uri", "ipp://localhost/ipp/print/job/1", 0x45)), 0x0400, "job"),
        (
            "ipp://localhost/ipp/print",
            (("job-uri", "ipp://localhost/ipp/print/job/1", 0x45),),
            0x0400,
            "job",
        ),
    ],
)
def test_job_targets_are_unambiguous_bounded_and_explain_rejections(
    endpoint, caplog, printer_uri, attributes, status, diagnostic
):
    header, _ = response_groups(_post(endpoint, packet(9, printer_uri=printer_uri, operation_attributes=attributes)))
    assert header[2] == status
    if diagnostic:
        assert any(
            record.levelname == "WARNING" and diagnostic in record.getMessage().lower() for record in caplog.records
        )


@pytest.mark.parametrize(
    "operation,attributes",
    [
        (9, (("job-id", 1, 0x21), ("", 2, 0x21))),
        (10, (("my-jobs", True, 0x22), ("", False, 0x22), ("requesting-user-name", "alice", 0x42))),
        (10, (("which-jobs", "all", 0x44), ("", "completed", 0x44))),
    ],
)
def test_single_valued_operation_attributes_do_not_silently_discard_additional_values(endpoint, operation, attributes):
    header, _ = response_groups(_post(endpoint, packet(operation, operation_attributes=attributes)))
    assert header[2] == 0x0400


@pytest.mark.parametrize(
    "language,status",
    [
        ("en-US", 0),
        ("not_a_language", 0x0400),
        ("en-x-" + "-".join(["abcdefgh"] * 6 + ["abcd"]), 0),
        ("en-x-" + "-".join(["abcdefgh"] * 6 + ["abcde"]), 0x0400),
    ],
)
def test_natural_language_tags_accept_valid_case_and_length_but_reject_invalid_values(
    endpoint, caplog, language, status
):
    fields = (
        ("attributes-charset", "utf-8", 0x47),
        ("attributes-natural-language", language, 0x48),
        ("printer-uri", PRINTER_URI, 0x45),
    )
    raw = struct.pack("!BBHi", 1, 1, 10, 73) + b"\x01" + b"".join(attribute(*field) for field in fields) + b"\x03"
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == status
    if status:
        assert any(
            record.levelname == "WARNING" and "language" in record.getMessage().lower() for record in caplog.records
        )


def test_a_positive_low_numbered_port_is_a_valid_uri_authority(endpoint):
    header, _ = response_groups(_post(endpoint, packet(10, printer_uri="ipp://localhost:1/ipp/print")))
    assert header[2] == 0


def test_non_print_operations_reject_document_data_with_an_explanation(endpoint, caplog):
    header, _ = response_groups(_post(endpoint, packet(4, document=b"%PDF-1.7\n")))
    assert header[2] == 0x0400
    assert any(record.levelname == "WARNING" and "document" in record.getMessage().lower() for record in caplog.records)


def test_a_printer_operation_cannot_be_redirected_to_a_job_uri(endpoint):
    header, _ = response_groups(
        _post(endpoint, packet(10, operation_attributes=(("job-uri", "ipp://localhost/ipp/print/job/1", 0x45),)))
    )
    assert header[2] == 0x0400
