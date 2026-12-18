"""Job transitions observed across rendering, native queue races, and retention."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
import win32print

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_ipp_multi_operation_jobs import send
from tests.test_printing_behavior import print_device as print_device


def test_native_impression_progress_and_job_timestamps_survive_finished_history(
    running_bridge, print_device, pdf_document, tmp_path
):
    windows, gdi, _, _ = print_device
    now = [1704067200.1]
    database = tmp_path / "accounting.sqlite3"
    with running_bridge(path=database, clock=lambda: now[0]) as address:
        _, created = _submit(address, pdf_document, job_attributes=(("copies", 3, 0x21),))
        job = created[2]
        identifier = job["job-id"][1][0]
        identity = job["job-uuid"]
        assert job["job-impressions"] == (0x21, [3])
        assert job["job-impressions-completed"] == (0x21, [0])
        assert job["date-time-at-creation"] == (0x31, [datetime(2024, 1, 1, microsecond=100000, tzinfo=timezone.utc)])
        assert job["time-at-creation"] == job["time-at-processing"] == (0x21, [0])
        assert job["date-time-at-processing"] == job["date-time-at-creation"]
        assert job["time-at-completed"] == (0x13, [None])
        native = windows.jobs[gdi.jobs[0].identifier]
        native.update(Status=16, TotalPages=3, PagesPrinted=1)
        now[0] += 10
        _, printing = _job(address, identifier)
        assert printing[2]["job-impressions-completed"] == (0x21, [1])
        native["PagesPrinted"] = 0
        assert _job(address, identifier)[1][2]["job-impressions-completed"] == (0x21, [1])
        native.update(Status=128, PagesPrinted=3)
        _, finished = _job(address, identifier)
        assert finished[2]["job-state"] == (0x23, [9])
        assert finished[2]["job-impressions-completed"] == (0x21, [3])
        assert finished[2]["time-at-completed"] == (0x21, [10])
        assert finished[2]["date-time-at-completed"] == (
            0x31,
            [datetime(2024, 1, 1, 0, 0, 10, 100000, tzinfo=timezone.utc)],
        )
        windows.jobs.clear()
    with running_bridge(path=database, clock=lambda: now[0]) as address:
        _, retained = _job(address, identifier)
        assert retained[2]["job-uuid"] == identity
        assert retained[2]["job-impressions-completed"] == (0x21, [3])


def test_job_event_times_remain_queryable_after_a_large_clock_jump(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    now = [1000.0]
    limits = ResourceLimits(finished_retention_minutes=2147483647)
    with running_bridge(clock=lambda: now[0], limits=limits) as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        now[0] += 2**31 + 10
        windows.jobs[gdi.jobs[0].identifier].update(Status=128, PagesPrinted=1)
        header, finished = _job(address, identifier)
        assert header[2] == 0
        assert finished[2]["job-state"] == (0x23, [9])
        assert finished[2]["time-at-creation"] == (0x21, [0])
        assert finished[2]["time-at-completed"] == (0x21, [2147483647])
        assert finished[2]["date-time-at-completed"] == (0x31, [datetime.fromtimestamp(now[0], timezone.utc)])


def test_history_expiring_during_native_queue_refresh_does_not_discard_the_new_jobs_settings_or_owner(
    running_bridge, print_device, pdf_document, monkeypatch
):
    windows, gdi, _, _ = print_device
    now = [1000.0]
    limits = ResourceLimits(max_tracked_jobs=2, finished_retention_minutes=1)
    with running_bridge(clock=lambda: now[0], limits=limits) as address:
        _, first = _submit(address, pdf_document)
        windows.jobs[gdi.jobs[0].identifier].update(Status=128, PagesPrinted=1)
        assert _job(address, first[2]["job-id"][1][0])[1][2]["job-state"] == (0x23, [9])
        assert _submit(address, pdf_document)[0][2] == 0
        now[0] += 59

        def delayed_queue_lookup(*args):
            result = windows.GetJob(*args)
            now[0] = 1061.0
            return result

        monkeypatch.setattr(win32print, "GetJob", delayed_queue_lookup)
        header, created = response_groups(
            _post(
                address,
                packet(
                    5,
                    operation_attributes=(
                        ("job-name", "Replenished capacity", 0x42),
                        ("requesting-user-name", "alice", 0x42),
                        ("requesting-user-uri", "mailto:alice@example.test", 0x45),
                    ),
                    job_attributes=(("copies", 2, 0x21),),
                ),
            )
        )
        assert header[2] == 0
        admitted = created[2]
        assert admitted["job-name"] == (0x42, ["Replenished capacity"])
        assert admitted["job-originating-user-name"] == (0x42, ["alice"])
        assert admitted["job-originating-user-uri"] == (0x45, ["mailto:alice@example.test"])
        assert admitted["job-state"] == (0x23, [4])
        assert send(address, admitted["job-id"][1][0], pdf_document)[0][2] == 0
        assert len(gdi.jobs) == 3 and gdi.jobs[2].sheets == 2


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
            _, groups = response_sequence(
                _post(address, packet(10, operation_attributes=(("requested-attributes", "all", 0x44),)))
            )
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
            _post(
                address,
                packet(
                    10, operation_attributes=(("which-jobs", "completed", 0x44), ("requested-attributes", "all", 0x44))
                ),
            )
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
            _post(
                address,
                packet(
                    10, operation_attributes=(("which-jobs", "completed", 0x44), ("requested-attributes", "all", 0x44))
                ),
            )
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
        assert header[2] == 0x0404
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
        assert header[2] == 0x0404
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
