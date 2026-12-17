"""Job transitions observed across rendering, native queue races, and retention."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
import win32print

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("stage", ["CreateDC", "draw"])
def test_cancellation_keeps_an_active_producer_processing_until_it_releases_resources(
    running_bridge, print_device, pdf_document, stage
):
    windows, gdi, _, _ = print_device
    entered, release = threading.Event(), threading.Event()
    now = [0.0]

    def blocked_device():
        entered.set()
        assert release.wait(timeout=3)

    gdi.hooks[stage] = blocked_device
    with (
        running_bridge(clock=lambda: now[0]) as address,
        ThreadPoolExecutor(max_workers=1) as clients,
    ):
        result = clients.submit(_submit, address, pdf_document)
        try:
            assert entered.wait(timeout=3)
            _, groups = response_sequence(_post(address, packet(10)))
            active = next(values for group, values in groups if group == 2)
            identifier = active["job-id"][1][0]
            assert active["job-state"] == (0x23, [5])
            assert active["job-state-reasons"] == (0x44, ["job-incoming"])
            header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
            assert header[2] == 0
            now[0] += 601
            _, processing = _job(address, identifier)
            assert processing[2]["job-state"] == (0x23, [5])
            assert processing[2]["job-state-reasons"] == (0x44, ["processing-to-stop-point"])
            _, completed = response_groups(
                _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
            )
            assert 2 not in completed
        finally:
            release.set()
        accepted, cancelled = result.result(timeout=3)
        assert accepted[2] == 0
        assert cancelled[2]["job-state"] == (0x23, [7])
        assert cancelled[2]["job-state-reasons"] == (0x44, ["job-canceled-by-user"])
        now[0] += 600
        assert _job(address, identifier)[0][2] == 0x0406
        assert not windows.jobs


@pytest.mark.parametrize("native_disposition", ["purged", "deleted"])
def test_finished_native_jobs_leave_retained_completed_history_then_expire(
    running_bridge, print_device, pdf_document, native_disposition
):
    windows, gdi, _, _ = print_device
    now = [0.0]
    with running_bridge(clock=lambda: now[0], limits=ResourceLimits(max_tracked_jobs=1)) as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        native_id = gdi.jobs[0].identifier
        if native_disposition == "purged":
            del windows.jobs[native_id]
        else:
            windows.jobs[native_id]["Status"] = 256
        _, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
        )
        finished = [values for group, values in groups if group == 2]
        assert len(finished) == 1
        assert finished[0]["job-id"] == (0x21, [identifier])
        expected = (0x12, [None]) if native_disposition == "purged" else (0x23, [7])
        assert finished[0]["job-state"] == expected
        now[0] += 600
        assert _job(address, identifier)[0][2] == 0x0406
        assert _submit(address, pdf_document)[0][2] == 0


def test_driver_failures_are_retained_as_aborted_system_errors(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    gdi.failures["CreateDC"] = OSError("The driver rejected its configured device")
    now = [0.0]
    with running_bridge(clock=lambda: now[0]) as address:
        assert _submit(address, pdf_document)[0][2] == 0x0500
        _, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
        )
        failed = [values for group, values in groups if group == 2]
        assert len(failed) == 1
        assert failed[0]["job-state"] == (0x23, [8])
        assert failed[0]["job-state-reasons"] == (0x44, ["aborted-by-system"])
        now[0] += 600
        assert _job(address, failed[0]["job-id"][1][0])[0][2] == 0x0406
        assert not windows.jobs


@pytest.mark.parametrize("terminal_status", [128, 256])
def test_cancel_does_not_delete_a_native_job_that_finishes_between_status_reads(
    running_bridge, print_device, pdf_document, monkeypatch, terminal_status
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        native_id = gdi.jobs[0].identifier
        get_job = windows.GetJob
        calls = 0

        def finish_between_reads(handle, job_id, level):
            nonlocal calls
            calls += 1
            if calls == 2:
                windows.jobs[native_id]["Status"] = terminal_status
            return get_job(handle, job_id, level)

        monkeypatch.setattr(win32print, "GetJob", finish_between_reads)
        header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert header[2] == 0x0405
        assert windows.jobs[native_id]["Status"] == terminal_status


def test_a_native_job_disappearing_during_set_job_is_not_an_internal_cancellation_error(
    running_bridge, print_device, pdf_document, monkeypatch
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        native_id = gdi.jobs[0].identifier
        set_job = windows.SetJob

        def disappear_before_delete(handle, job_id, level, info, command):
            del windows.jobs[job_id]
            return set_job(handle, job_id, level, info, command)

        monkeypatch.setattr(win32print, "SetJob", disappear_before_delete)
        header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert header[2] == 0x0405
        assert native_id not in windows.jobs


def test_the_first_valid_native_job_identifier_can_be_tracked_and_cancelled(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    windows.next_job = 1
    with running_bridge() as address:
        header, created = _submit(address, pdf_document)
        assert header[2] == 0
        assert gdi.jobs[0].identifier == 1
        identifier = created[2]["job-id"][1][0]
        assert _job(address, identifier)[1][2]["job-state"] == (0x23, [3])
        cancelled, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert cancelled[2] == 0
        assert not windows.jobs
