"""A staged job can retain native defaults instead of requiring explicit dimensions."""

from airprint.jobs import JobOptions
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_printing_behavior import print_device as print_device
from tests.test_resource_lifetimes import resource_servers as resource_servers


def test_staged_native_defaults_can_be_restored_and_printed_by_an_ipp_client(
    resource_servers, print_device, pdf_document
):
    _, gdi, _, _ = print_device
    server = resource_servers()
    options = JobOptions(None, 1, None, None, "Native defaults")
    job = server.jobs.create("Canon", "Native defaults", "alice", options)
    header, groups = response_groups(
        _post(
            server.server_address,
            packet(
                6,
                operation_attributes=(("job-id", job.id, 0x21), ("last-document", True, 0x22)),
                document=pdf_document,
            ),
        )
    )
    assert header[2] == 0
    assert groups[2]["job-name"] == (0x42, ["Native defaults"])
    assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1
