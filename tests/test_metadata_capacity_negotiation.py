"""Operator metadata limits govern admission, including unusually large valid selections."""

import struct

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import media_collection, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_printing_behavior import print_device as print_device
from tests.test_resource_lifetimes import resource_servers as resource_servers


def test_a_stock_selection_that_fits_its_actual_persisted_budget_can_be_printed(
    resource_servers, print_device, pdf_document, tmp_path
):
    _, gdi, _, _ = print_device
    attributes = media_collection(21000, 29700)
    generous = resource_servers()
    header, groups = response_groups(_post(generous.server_address, packet(5, job_attributes=attributes)))
    assert header[2] == 0
    job = generous.jobs.get(groups[2]["job-id"][1][0], "Canon")
    assert job.options is not None
    persisted = tmp_path / "accepted-options.json"
    persisted.write_text(job.options, encoding="utf-8")
    exact = resource_servers(limits=ResourceLimits(max_job_metadata_bytes=persisted.stat().st_size))
    header, _ = response_groups(
        _post(exact.server_address, packet(2, job_attributes=attributes, document=pdf_document))
    )
    assert header[2] == 0
    assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1


def test_an_expanded_metadata_budget_is_honored_for_a_large_valid_page_selection(
    resource_servers, print_device, pdf_document
):
    _, gdi, _, _ = print_device
    ranges = tuple(
        ("page-ranges" if index == 0 else "", struct.pack("!ii", number, number), 0x33)
        for index, number in enumerate(range(1, 6000, 2))
    )
    server = resource_servers(limits=ResourceLimits(max_job_metadata_bytes=256 * 1024))
    header, _ = response_groups(_post(server.server_address, packet(2, job_attributes=ranges, document=pdf_document)))
    assert header[2] == 0
    assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1
