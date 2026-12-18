"""IPP signed-short lengths cannot turn malformed attributes into printable jobs."""

import pytest

from airprint.ipp import extract_document_data
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("encoded_length", [0x8000, 0xFFFF])
def test_negative_ipp_value_lengths_are_rejected_before_output(
    running_bridge, print_device, pdf_document, encoded_length
):
    _, gdi, _, _ = print_device
    request = packet(
        2,
        job_attributes=(("vendor-data", b"x" * encoded_length, 0x30),),
        document=pdf_document,
    )
    with running_bridge() as address:
        header, _ = response_groups(_post(address, request))
        assert header[2] == 0x0400
        assert not gdi.jobs


def test_the_largest_positive_ipp_value_length_is_not_mistaken_for_a_negative_length(running_bridge, print_device):
    _, gdi, _, _ = print_device
    value = b"x" * 32767
    request = packet(
        4,
        operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
        job_attributes=(("vendor-data", value, 0x30),),
    )
    with running_bridge() as address:
        header, groups = response_groups(_post(address, request))
        assert header[2] == 0x040B
        assert groups[5]["vendor-data"] == (0x30, [value])
        assert not gdi.jobs


def test_legacy_document_detection_does_not_extract_output_through_a_negative_attribute_length(pdf_document):
    request = packet(
        2,
        job_attributes=(("vendor-data", b"x" * 32768, 0x30),),
        document=pdf_document,
    )
    assert extract_document_data(request) == b""
