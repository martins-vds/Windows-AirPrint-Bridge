"""Multi-operation clients retain document ownership until closure or cancellation."""

import io
import re
import struct

import pytest
from PIL import Image

from airprint.limits import ResourceLimits
from airprint.tracking import JobRegistry, JobRegistryInUse
from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_client_negotiation import Client
from tests.test_ipp_conformance import _job, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def create(address, *, owner="alice", name="Staged invoice", copies=2):
    header, groups = response_groups(
        _post(
            address,
            packet(
                5,
                operation_attributes=(
                    ("requesting-user-name", owner, 0x42),
                    ("job-name", name, 0x42),
                ),
                job_attributes=(("copies", copies, 0x21),),
            ),
        )
    )
    assert header[2] == 0
    return groups[2]["job-id"][1][0]


def send(address, identifier, document=b"", *, last=True):
    return response_groups(
        _post(
            address,
            packet(
                6,
                operation_attributes=(
                    ("job-id", identifier, 0x21),
                    ("last-document", last, 0x22),
                    ("requesting-user-name", "alice", 0x42),
                ),
                document=document,
            ),
        )
    )


def close(address, identifier):
    return response_groups(
        _post(
            address,
            packet(
                0x3B,
                operation_attributes=(
                    ("job-id", identifier, 0x21),
                    ("requesting-user-name", "alice", 0x42),
                ),
            ),
        )
    )


@pytest.mark.parametrize("finalization", ["last-document", "close-job", "empty-final-document"])
def test_document_is_printed_once_with_created_settings_when_the_job_is_closed(
    running_bridge, print_device, pdf_document, caplog, finalization
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        identifier = create(address)
        _, waiting = _job(address, identifier)
        assert waiting[2]["job-state"][1] == [4]
        assert not gdi.jobs
        header, _ = send(address, identifier, pdf_document, last=finalization == "last-document")
        assert header[2] == 0
        if finalization != "last-document":
            assert not gdi.jobs
            result, _ = close(address, identifier) if finalization == "close-job" else send(address, identifier)
            assert result[2] == 0
        _, queued = _job(address, identifier)
        assert queued[2]["job-name"] == (0x42, ["Staged invoice"])
        assert queued[2]["job-state"] == (0x23, [3])
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 2
        caplog.clear()
        assert send(address, identifier)[0][2] == 0x0404
        assert any(
            "rejected" in record.getMessage().lower() and str(identifier) in re.findall(r"\b\d+\b", record.getMessage())
            for record in caplog.records
        )
        closed, _ = close(address, identifier)
        assert closed[2] == 0x0404 and len(gdi.jobs) == 1


def test_an_empty_job_can_be_closed_without_creating_a_native_print_job(running_bridge, print_device):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        identifier = create(address)
        header, _ = close(address, identifier)
        assert header[2] == 0
        _, finished = _job(address, identifier)
        assert finished[2]["job-state"] == (0x23, [9])
        assert not gdi.jobs


def test_a_second_data_document_is_rejected_without_losing_the_first(
    running_bridge, print_device, pdf_document, caplog
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        identifier = create(address)
        assert send(address, identifier, pdf_document, last=False)[0][2] == 0
        assert send(address, identifier, pdf_document, last=False)[0][2] == 0x0509
        assert any(
            "rejected" in record.getMessage().lower() and str(identifier) in re.findall(r"\b\d+\b", record.getMessage())
            for record in caplog.records
            if record.levelname == "WARNING"
        )
        closed, _ = close(address, identifier)
        assert closed[2] == 0
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 2


@pytest.mark.parametrize(
    "problem,status", [("missing-last-document", 0x0400), ("empty-nonfinal", 0x0400), ("other-owner", 0x0403)]
)
def test_invalid_send_document_requests_leave_the_created_job_usable(
    running_bridge, print_device, pdf_document, caplog, problem, status
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        identifier = create(address, copies=1)
        attributes = [("job-id", identifier, 0x21)]
        if problem != "missing-last-document":
            attributes.append(("last-document", False, 0x22))
        if problem == "other-owner":
            attributes.append(("requesting-user-name", "bob", 0x42))
        header, _ = response_groups(
            _post(
                address,
                packet(
                    6,
                    operation_attributes=tuple(attributes),
                    document=b"" if problem == "empty-nonfinal" else pdf_document,
                ),
            )
        )
        assert header[2] == status and not gdi.jobs
        messages = [
            record.getMessage().lower()
            for record in caplog.records
            if record.levelname == "WARNING" and "rejected" in record.getMessage().lower()
        ]
        if problem == "other-owner":
            assert any(str(identifier) in re.findall(r"\b\d+\b", message) for message in messages)
        else:
            assert any(
                ("last-document" if problem == "missing-last-document" else "last document") in m for m in messages
            )
        assert send(address, identifier, pdf_document)[0][2] == 0
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1


def test_cancelled_staging_releases_capacity_for_another_job(running_bridge, pdf_document):
    with running_bridge(limits=ResourceLimits(max_staged_bytes=len(pdf_document))) as address:
        first, second = create(address), create(address)
        assert send(address, first, pdf_document, last=False)[0][2] == 0
        assert send(address, second, pdf_document, last=False)[0][2] == 0x0507
        canceled, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", first, 0x21),))))
        assert canceled[2] == 0
        assert _job(address, first)[1][2]["job-state"] == (0x23, [7])
        assert send(address, second, pdf_document)[0][2] == 0


def test_staging_accounts_for_all_open_documents_before_reusing_canceled_capacity(running_bridge, pdf_document):
    with running_bridge(limits=ResourceLimits(max_staged_bytes=2 * len(pdf_document))) as address:
        first, second, third = [create(address) for _ in range(3)]
        assert send(address, first, pdf_document, last=False)[0][2] == 0
        assert send(address, second, pdf_document, last=False)[0][2] == 0
        assert send(address, third, pdf_document, last=False)[0][2] == 0x0507
        header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", second, 0x21),))))
        assert header[2] == 0
        assert send(address, third, pdf_document, last=False)[0][2] == 0
        assert send(address, second, pdf_document, last=False)[0][2] == 0x0404
        assert _job(address, first)[1][2]["job-state"] == (0x23, [4])


@pytest.mark.parametrize("finalization", ["last-document", "close-job"])
def test_staged_image_finalization_enforces_the_servers_decode_budget(running_bridge, print_device, finalization):
    _, gdi, _, _ = print_device
    data = io.BytesIO()
    with Image.new("RGB", (10, 10), "red") as image:
        image.save(data, "PNG")
    with running_bridge(limits=ResourceLimits(max_raster_bytes=200)) as address:
        identifier = create(address)
        header, _ = response_groups(
            _post(
                address,
                packet(
                    6,
                    operation_attributes=(
                        ("job-id", identifier, 0x21),
                        ("last-document", finalization == "last-document", 0x22),
                        ("document-format", "image/png", 0x49),
                    ),
                    document=data.getvalue(),
                ),
            )
        )
        if finalization == "close-job":
            assert header[2] == 0 and not gdi.jobs
            header, _ = close(address, identifier)
        assert header[2] == 0x0408 and not gdi.jobs
        assert _job(address, identifier)[1][2]["job-state"] == (0x23, [8])


@pytest.mark.parametrize("invalid", [0, -1])
def test_nonpositive_cancel_selections_leave_valid_jobs_untouched(running_bridge, caplog, invalid):
    with running_bridge() as address:
        retained = create(address)
        header, _ = response_groups(
            _post(
                address,
                packet(
                    0x39,
                    operation_attributes=(
                        ("requesting-user-name", "alice", 0x42),
                        ("job-ids", retained, 0x21),
                        ("", invalid, 0x21),
                    ),
                ),
            )
        )
        assert header[2] == 0x0400
        assert any("positive" in record.getMessage().lower() for record in caplog.records)
        assert _job(address, retained)[1][2]["job-state"] == (0x23, [4])


def test_anonymous_cancel_my_jobs_does_not_cancel_a_named_users_job(running_bridge):
    with running_bridge() as address:
        header, created = response_groups(_post(address, packet(5)))
        assert header[2] == 0
        anonymous = created[2]["job-id"][1][0]
        named = create(address)
        header, _ = response_groups(_post(address, packet(0x39)))
        assert header[2] == 0
        assert _job(address, anonymous)[1][2]["job-state"] == (0x23, [7])
        assert _job(address, named)[1][2]["job-state"] == (0x23, [4])


@pytest.mark.parametrize("fidelity", [False, True])
def test_create_job_reports_ignored_settings_or_rejects_them_before_creation(running_bridge, fidelity):
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    5,
                    operation_attributes=(("ipp-attribute-fidelity", fidelity, 0x22),),
                    job_attributes=(("sides", "two-sided-long-edge", 0x44),),
                ),
            )
        )
        assert header[2] == (0x040B if fidelity else 0x0001)
        assert groups[5]["sides"] == (0x44, ["two-sided-long-edge"])
        if fidelity:
            _, jobs = response_groups(_post(address, packet(10)))
            assert 2 not in jobs
        else:
            assert groups[2]["job-state"] == (0x23, [4])


@pytest.mark.parametrize("operation", [4, 5])
def test_configured_metadata_capacity_allows_large_valid_job_templates(running_bridge, operation):
    ranges = tuple(
        ("page-ranges" if index == 0 else "", struct.pack("!ii", 2 * index + 1, 2 * index + 1), 0x33)
        for index in range(3000)
    )
    with running_bridge(limits=ResourceLimits(max_job_metadata_bytes=128 * 1024)) as address:
        header, groups = response_groups(_post(address, packet(operation, job_attributes=ranges)))
        assert header[2] == 0
        if operation == 5:
            identifier = groups[2]["job-id"][1][0]
            _, retained = _job(address, identifier)
            assert retained[2]["job-state"] == (0x23, [4])
            assert retained[2]["page-ranges"] == (
                0x33,
                [(2 * index + 1, 2 * index + 1) for index in range(3000)],
            )


def test_a_second_registry_cannot_delete_a_live_owners_pending_document(
    running_bridge, pdf_document, print_device, tmp_path
):
    _, gdi, _, _ = print_device
    database = tmp_path / "exclusive.sqlite3"
    with running_bridge(path=database) as address:
        identifier = create(address)
        assert send(address, identifier, pdf_document, last=False)[0][2] == 0
        with pytest.raises(JobRegistryInUse):
            JobRegistry(database, ResourceLimits())
        closed, _ = close(address, identifier)
        assert closed[2] == 0
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 2


@pytest.mark.parametrize("seconds", [60, 2147483647])
def test_multi_operation_timeout_aborts_the_job_and_releases_staging(running_bridge, pdf_document, seconds):
    now = [1000.0]
    limits = ResourceLimits.from_config(
        {"max_staged_bytes": len(pdf_document), "multi_operation_timeout_seconds": seconds}
    )
    with running_bridge(limits=limits, clock=lambda: now[0]) as address:
        client = Client(address)
        timeout = client.values("multiple-operation-time-out", 0x21)[0]
        action = client.values("multiple-operation-time-out-action", 0x44)[0]
        identifier = create(address)
        assert send(address, identifier, pdf_document, last=False)[0][2] == 0
        now[0] += timeout - 1
        assert _job(address, identifier)[1][2]["job-state"] == (0x23, [4])
        now[0] += 1
        expired = _job(address, identifier)[1][2]
        assert action == "abort-job"
        assert expired["job-state"] == (0x23, [8])
        assert expired["job-state-reasons"] == (0x44, ["aborted-by-system"])
        replacement = create(address)
        assert send(address, replacement, pdf_document)[0][2] == 0


def test_cancel_my_jobs_prevalidates_ownership_before_cancelling_any_selected_job(running_bridge):
    with running_bridge() as address:
        alice = create(address)
        bob = create(address, owner="bob")
        rejected, _ = response_groups(
            _post(
                address,
                packet(
                    0x39,
                    operation_attributes=(
                        ("requesting-user-name", "alice", 0x42),
                        ("job-ids", alice, 0x21),
                        ("", bob, 0x21),
                    ),
                ),
            )
        )
        assert rejected[2] == 0x0403
        assert _job(address, alice)[1][2]["job-state"] == (0x23, [4])
        accepted, _ = response_groups(
            _post(address, packet(0x39, operation_attributes=(("requesting-user-name", "alice", 0x42),)))
        )
        assert accepted[2] == 0
        assert _job(address, alice)[1][2]["job-state"] == (0x23, [7])
        assert _job(address, bob)[1][2]["job-state"] == (0x23, [4])


@pytest.mark.parametrize("kind,status", [("unknown", 0x0406), ("owner", 0x0403), ("finished", 0x0404)])
def test_cancel_my_jobs_reports_all_invalid_selections_without_cancelling_valid_jobs(
    running_bridge, caplog, kind, status
):
    with running_bridge() as address:
        retained = create(address)
        if kind == "unknown":
            invalid = [999999, 1000000]
        else:
            invalid = [create(address, owner="bob" if kind == "owner" else "alice") for _ in range(2)]
            if kind == "finished":
                for identifier in invalid:
                    closed, _ = close(address, identifier)
                    assert closed[2] == 0
        header, groups = response_groups(
            _post(
                address,
                packet(
                    0x39,
                    operation_attributes=(
                        ("requesting-user-name", "alice", 0x42),
                        ("job-ids", retained, 0x21),
                        *(("", identifier, 0x21) for identifier in invalid),
                    ),
                ),
            )
        )
        assert header[2] == status
        assert groups[5]["job-ids"] == (0x21, invalid)
        assert any(
            "selected" in record.getMessage().lower() and "cancel" in record.getMessage().lower()
            for record in caplog.records
        )
        assert _job(address, retained)[1][2]["job-state"] == (0x23, [4])


@pytest.mark.parametrize("conflict", [("limit", 1, 0x21), ("my-jobs", True, 0x22), ("which-jobs", "all", 0x44)])
def test_get_jobs_pagination_and_job_id_selection_include_the_requested_history(running_bridge, caplog, conflict):
    now = [1000.0]
    with running_bridge(clock=lambda: now[0]) as address:
        client = Client(address)
        assert client.values("job-ids-supported", 0x22) == [True]
        first, second, third = [create(address) for _ in range(3)]
        header, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("first-index", 2, 0x21), ("limit", 1, 0x21))))
        )
        assert header[2] == 0
        assert [attributes["job-id"][1][0] for group, attributes in groups if group == 2] == [second]
        closed, _ = close(address, third)
        assert closed[2] == 0
        now[0] += 1
        closed, _ = close(address, first)
        assert closed[2] == 0
        _, history = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
        )
        assert [attributes["job-id"][1][0] for group, attributes in history if group == 2] == [first, third]
        _, selected = response_sequence(
            _post(address, packet(10, operation_attributes=(("job-ids", third, 0x21), ("", second, 0x21))))
        )
        assert {attributes["job-id"][1][0] for group, attributes in selected if group == 2} == {second, third}
        conflict, _ = response_groups(
            _post(address, packet(10, operation_attributes=(("job-ids", second, 0x21), conflict)))
        )
        assert conflict[2] == 0x040E
        assert any("conflict" in record.getMessage().lower() for record in caplog.records)
