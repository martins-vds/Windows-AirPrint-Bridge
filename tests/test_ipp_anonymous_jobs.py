"""Optional identity attributes have usable defaults and remain filterable."""

from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_a_client_without_identity_can_find_its_jobs_without_seeing_named_users_jobs(running_bridge, pdf_document):
    with running_bridge() as address:
        accepted, anonymous = response_groups(_post(address, packet(2, document=pdf_document)))
        assert accepted[2] == 0
        identifier = anonymous[2]["job-id"][1][0]
        assert anonymous[2]["job-name"][1][0]
        assert _submit(address, pdf_document, user="alice")[0][2] == 0
        listed, groups = response_sequence(
            _post(
                address,
                packet(
                    10,
                    operation_attributes=(("my-jobs", True, 0x22), ("requesting-user-name", "anonymous", 0x42)),
                ),
            )
        )
        assert listed[2] == 0
        assert [fields["job-id"][1][0] for group, fields in groups if group == 2] == [identifier]
        _, saved = _job(address, identifier)
        assert saved[2]["job-originating-user-name"] == (0x42, ["anonymous"])
        assert saved[2]["job-originating-user-uri"] == (0x12, [None])
