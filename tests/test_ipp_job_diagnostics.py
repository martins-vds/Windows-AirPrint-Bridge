"""Job diagnostics distinguish lost native history, successful cancellation and cleanup failure."""

import re
import threading

import pytest

from airprint.jobs import JobCancelled, JobProgress
from airprint.windows import spool_to_printer
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device
from tests.windows_fakes import WindowsError


@pytest.mark.parametrize("disposition", ["purged", "reused"])
def test_lost_native_history_is_unknown_and_explained_without_cancelling_a_recycled_id(
    running_bridge, print_device, pdf_document, caplog, disposition
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        native_id = gdi.jobs[0].identifier
        if disposition == "purged":
            del windows.jobs[native_id]
        else:
            windows.jobs[native_id]["pDocument"] = "Unrelated invoice"
            windows.jobs[native_id]["pUserName"] = "bob"
        header, missing = _job(address, identifier)
        assert header[2] == 0
        assert missing[2]["job-state"] == (0x12, [None])
        assert missing[2]["job-state-reasons"] == (0x12, [None])
        rejected, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert rejected[2] == 0x0405
        if disposition == "reused":
            assert windows.jobs[native_id]["pDocument"] == "Unrelated invoice"
    words = ("Canon", "reus", "unrelated") if disposition == "reused" else ("disappeared", "unknown")
    assert any(
        record.levelname == "WARNING"
        and str(native_id) in record.getMessage()
        and all(word.casefold() in record.getMessage().casefold() for word in words)
        for record in caplog.records
    )


def test_accepted_cancellation_retains_the_user_cancellation_reason_and_identifies_the_job(
    running_bridge, pdf_document, caplog
):
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        accepted, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert accepted[2] == 0
        _, stopped = _job(address, identifier)
        assert stopped[2]["job-state"] == (0x23, [7])
        assert stopped[2]["job-state-reasons"] == (0x44, ["job-canceled-by-user"])
    assert any(
        "cancel" in record.getMessage().casefold()
        and "accept" in record.getMessage().casefold()
        and str(identifier) in re.findall(r"\w+", record.getMessage())
        for record in caplog.records
    )


def test_a_precancelled_local_document_is_not_queued_and_its_file_is_identified(print_device, tmp_path, caplog):
    _, gdi, _, _ = print_device
    path = make_pdf(tmp_path / "cancelled.pdf")
    cancelled = threading.Event()
    cancelled.set()
    observed: list[int] = []
    with pytest.raises(JobCancelled):
        spool_to_printer(path, "Canon", progress=JobProgress("Local invoice", observed.append, cancelled))
    assert not gdi.jobs
    assert any(path in record.getMessage() and "cancel" in record.getMessage().casefold() for record in caplog.records)


def test_abort_failure_preserves_the_rendering_error_and_reports_the_native_cleanup_cause(
    print_device, tmp_path, caplog
):
    _, gdi, _, _ = print_device
    rendering_error = WindowsError(8, "StretchDIBits", "Not enough memory")
    abort_error = WindowsError(5, "AbortDoc", "Access is denied")
    gdi.failures.update(draw=rendering_error, AbortDoc=abort_error)
    with pytest.raises(WindowsError) as failed:
        spool_to_printer(make_pdf(tmp_path / "failed.pdf"), "Canon")
    assert failed.value is rendering_error
    assert any(
        record.levelname == "ERROR"
        and "abort" in record.getMessage().casefold()
        and "job" in record.getMessage().casefold()
        and record.exc_info
        and record.exc_info[1] is abort_error
        and record.exc_info[2] is not None
        for record in caplog.records
    )
