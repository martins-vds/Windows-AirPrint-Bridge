"""Native failures remain explicit, correlated, and retryable through IPP."""

import re

import pytest
import win32print

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device
from tests.windows_fakes import WindowsError


@pytest.mark.parametrize("condition", ["no-papers", "sizes-disappeared", "zero-width"])
def test_unusable_driver_forms_are_not_advertised_as_an_idle_usable_printer(
    running_bridge, print_device, monkeypatch, caplog, condition
):
    windows, _, _, _ = print_device
    expected = "paper identifiers"
    if condition == "no-papers":
        windows.forms.clear()
    elif condition == "sizes-disappeared":
        original = windows.DeviceCapabilities

        def capabilities(printer, port, capability):
            return () if capability == 3 else original(printer, port, capability)

        monkeypatch.setattr(win32print, "DeviceCapabilities", capabilities)
        expected = "paper sizes"
    else:
        windows.forms = [(256, {"x": 0, "y": 1500}, "Unconfigured custom form")]
        expected = "nonpositive"
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(11, request_id=8642)))
        assert header[2] == 0x0500
    assert any(
        record.levelname == "ERROR"
        and "8642" in record.getMessage()
        and record.exc_info
        and expected in str(record.exc_info[1]).casefold()
        for record in caplog.records
    )


def test_missing_default_devmode_uses_a_reported_form_and_explains_the_fallback(
    running_bridge, print_device, pdf_document, monkeypatch, caplog
):
    windows, gdi, _, _ = print_device
    original = windows.GetPrinter

    def properties(handle, level):
        return {**original(handle, level), "pDevMode": None}

    monkeypatch.setattr(win32print, "GetPrinter", properties)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        default = groups[4]["media-default"][1][0]
        assert default in groups[4]["media-supported"][1]
        assert _submit(address, pdf_document)[0][2] == 0
    assert gdi.jobs[0].last_page.size == (595, 842)
    assert any(
        record.levelname == "WARNING"
        and default in record.getMessage()
        and "default" in record.getMessage().casefold()
        and "using" in record.getMessage().casefold()
        for record in caplog.records
    )
    assert any(
        record.levelname == "INFO" and default in record.getMessage() and "media" in record.getMessage().casefold()
        for record in caplog.records
    )


@pytest.mark.parametrize("operation,native_operation", [(9, "GetJob"), (8, "SetJob")])
def test_native_permission_errors_do_not_become_success_or_poison_later_status_queries(
    running_bridge, print_device, pdf_document, caplog, operation, native_operation
):
    windows, _, _, _ = print_device
    with running_bridge() as address:
        accepted, job = _submit(address, pdf_document)
        assert accepted[2] == 0
        identifier = job[2]["job-id"][1][0]
        failure = WindowsError(5, native_operation, "Access is denied")
        windows.failures[native_operation] = failure
        failed, _ = response_groups(
            _post(address, packet(operation, request_id=8642, operation_attributes=(("job-id", identifier, 0x21),)))
        )
        assert failed[2] == 0x0500
        windows.failures.clear()
        status, unchanged = _job(address, identifier)
        assert status[2] == 0
        assert unchanged[2]["job-state"] == (0x23, [3])
    assert any(
        record.levelname == "ERROR"
        and "8642" in record.getMessage()
        and "failed" in record.getMessage().casefold()
        and record.exc_info
        and record.exc_info[1] is failure
        and record.exc_info[2] is not None
        for record in caplog.records
    )


@pytest.mark.parametrize("condition", ["completed", "purged-after-snapshot", "purged-before-delete"])
def test_uncancellable_native_jobs_are_identified_in_the_rejection_diagnostic(
    running_bridge, print_device, pdf_document, monkeypatch, caplog, condition
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        assert _submit(address, pdf_document)[0][2] == 0
        native_id = gdi.jobs[0].identifier
        _, listed = response_groups(_post(address, packet(10)))
        identifier = listed[2]["job-id"][1][0]
        if condition == "completed":
            windows.jobs[native_id]["Status"] = 128
        elif condition == "purged-after-snapshot":
            original_get = windows.GetJob

            def stale_snapshot(handle, job_id, level):
                snapshot = original_get(handle, job_id, level)
                windows.jobs.pop(job_id, None)
                return snapshot

            monkeypatch.setattr(win32print, "GetJob", stale_snapshot)
        else:
            original_delete = windows.SetJob

            def purged_before_delete(handle, job_id, level, info, command):
                windows.jobs.pop(job_id, None)
                return original_delete(handle, job_id, level, info, command)

            monkeypatch.setattr(win32print, "SetJob", purged_before_delete)
        rejected, _ = response_groups(
            _post(address, packet(8, request_id=8642, operation_attributes=(("job-id", identifier, 0x21),)))
        )
        assert rejected[2] == 0x0405
    assert any(
        "8642" in record.getMessage()
        and "cancel" in record.getMessage().casefold()
        and str(identifier) in re.findall(r"\w+", record.getMessage())
        for record in caplog.records
    )
