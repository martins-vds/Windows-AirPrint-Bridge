"""Native cancellation acknowledgments cannot finish a still-running producer."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device
from tests.windows_fakes import WindowsError


@pytest.mark.parametrize("origin", ["client", "device"])
def test_native_queue_changes_do_not_finish_an_active_renderer(running_bridge, print_device, pdf_document, origin):
    windows, gdi, _, _ = print_device
    windows.delayed_delete = True
    entered, release = threading.Event(), threading.Event()

    def blocked_native_draw():
        entered.set()
        assert release.wait(timeout=3)

    gdi.hooks["draw"] = blocked_native_draw
    with running_bridge() as address, ThreadPoolExecutor(max_workers=1) as clients:
        result = clients.submit(_submit, address, pdf_document)
        try:
            assert entered.wait(timeout=3)
            _, jobs = response_groups(_post(address, packet(10)))
            identifier = jobs[2]["job-id"][1][0]
            native_id = gdi.jobs[0].identifier
            if origin == "client":
                accepted, _ = response_groups(
                    _post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),)))
                )
                assert accepted[2] == 0
                windows.jobs[native_id]["Status"] = 0
            else:
                windows.jobs[native_id]["Status"] = 256
                gdi.failures["draw"] = WindowsError(63, "StretchDIBits", "The print job was deleted")
            _, stopping = _job(address, identifier)
            assert stopping[2]["job-state"] == (0x23, [5])
            assert stopping[2]["job-state-reasons"] == (0x44, ["processing-to-stop-point"])
            _, completed = response_groups(
                _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
            )
            assert 2 not in completed
        finally:
            release.set()
        header, _ = result.result(timeout=3)
        assert header[2] == (0 if origin == "client" else 0x0500)
        _, finished = _job(address, identifier)
        assert finished[2]["job-state"] == (0x23, [7 if origin == "client" else 8])
        assert finished[2]["job-state-reasons"] == (
            0x44,
            ["job-canceled-by-user" if origin == "client" else "aborted-by-system"],
        )
        assert gdi.jobs[0].state == "cancelled"
        assert not windows.jobs
