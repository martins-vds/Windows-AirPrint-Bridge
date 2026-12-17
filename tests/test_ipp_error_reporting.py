"""Operational diagnostics explain rejected client input without losing correlation."""

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize(
    "operation,attributes,status,explanation",
    [
        (4, (("document-format", "application/postscript", 0x49),), 0x040A, "format"),
        (4, (("compression", "gzip", 0x44),), 0x040F, "compress"),
        (4, (("copies", 99, 0x21),), 0x0400, "group"),
        (10, (("limit", -1, 0x21),), 0x0400, "limit"),
        (10, (("my-jobs", b"", 0x22),), 0x0400, "boolean"),
        (9, (("job-id", b"\x00\x01", 0x21),), 0x0400, "integer"),
        (9, (("job-id", 7192, 0x21),), 0x0406, "7192"),
        (10, (("which-jobs", "all", 0x44), ("", "completed", 0x44)), 0x0400, "which-jobs"),
        (10, (("my-jobs", True, 0x22), ("", False, 0x22)), 0x0400, "my-jobs"),
        (9, (("job-id", 1, 0x21), ("", 2, 0x21)), 0x0400, "job-id"),
    ],
)
def test_rejections_explain_the_cause_and_identify_the_request(
    running_bridge, caplog, operation, attributes, status, explanation
):
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(operation, request_id=8642, operation_attributes=attributes)))
        assert header[2] == status
        assert any(
            "8642" in record.getMessage() and explanation in record.getMessage().casefold() for record in caplog.records
        )


def test_a_deleting_printer_reports_why_validation_is_unavailable(running_bridge, print_device, caplog):
    windows, _, _, _ = print_device
    windows.status = 4
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(4, request_id=8642)))
        assert header[2] == 0x0506
        assert any(
            "8642" in record.getMessage() and "accept" in record.getMessage().casefold() for record in caplog.records
        )


def test_unsupported_job_values_remain_explained_when_fidelity_prevents_substitution(running_bridge, caplog):
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    4,
                    request_id=8642,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=(("copies", 100, 0x21),),
                ),
            )
        )
        assert header[2] == 0x040B
        assert groups[5]["copies"] == (0x21, [100])
        assert any(
            "8642" in record.getMessage() and "unsupported" in record.getMessage().casefold()
            for record in caplog.records
        )
