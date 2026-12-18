"""Client-supplied URI identity survives job history but does not confer authority."""

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_ipp_multi_operation_jobs import send
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("operation", [2, 5])
@pytest.mark.parametrize(
    "uri",
    [
        "mailto:alice@example.test",
        "https://identity.example.test/users/alice",
        "MailTo:alice%2bbridge@example.test",
    ],
)
def test_originating_uri_survives_submission_and_registry_restart(
    running_bridge, pdf_document, print_device, tmp_path, operation, uri
):
    database = tmp_path / "identity.sqlite3"
    with running_bridge(path=database) as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    operation,
                    operation_attributes=(
                        ("requesting-user-name", "alice", 0x42),
                        ("requesting-user-uri", uri, 0x45),
                    ),
                    document=pdf_document if operation == 2 else b"",
                ),
            )
        )
        assert header[2] == 0
        identifier = groups[2]["job-id"][1][0]
        assert groups[2]["job-originating-user-uri"] == (0x45, [uri])
        if operation == 5:
            denied, _ = response_groups(
                _post(
                    address,
                    packet(
                        0x39,
                        operation_attributes=(
                            ("requesting-user-name", "bob", 0x42),
                            ("requesting-user-uri", uri, 0x45),
                            ("job-ids", identifier, 0x21),
                        ),
                    ),
                )
            )
            assert denied[2] == 0x0403
            assert send(address, identifier, pdf_document)[0][2] == 0
    with running_bridge(path=database) as address:
        header, groups = _job(address, identifier)
        assert header[2] == 0
        assert groups[2]["job-originating-user-uri"] == (0x45, [uri])
        assert groups[2]["job-originating-user-name"] == (0x42, ["alice"])


@pytest.mark.parametrize(
    "values",
    [
        (("requesting-user-uri", "", 0x45),),
        (("requesting-user-uri", "/relative/alice", 0x45),),
        (("requesting-user-uri", "mailto:alice%GG@example.test", 0x45),),
        (("requesting-user-uri", "mailto:alice smith@example.test", 0x45),),
        (("requesting-user-uri", "urn:" + "x" * 1020, 0x45),),
        (("requesting-user-uri", "mailto:alice@example.test", 0x42),),
        (("requesting-user-uri", "urn:alice", 0x45), ("", "urn:bob", 0x45)),
    ],
)
def test_invalid_user_identity_is_rejected_before_job_creation(running_bridge, pdf_document, print_device, values):
    _, device, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(2, operation_attributes=values, document=pdf_document)))
        assert header[2] == 0x0400
        listed, groups = response_groups(_post(address, packet(10)))
        assert listed[2] == 0 and 2 not in groups
        assert not device.jobs
