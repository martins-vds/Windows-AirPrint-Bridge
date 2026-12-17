"""Acknowledged cancellation stops new native output, allowing only work already in flight."""

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("stage,hook", [("preparing", "CreateDC"), ("band", "draw"), ("page", "EndPage")])
def test_acknowledged_cancellation_does_not_send_new_pages_or_bands_to_the_device(
    running_bridge, print_device, tmp_path, stage, hook
):
    windows, gdi, _, _ = print_device
    document = Path(make_pdf(tmp_path / "two-pages.pdf", colors=((1, 0, 0), (0, 0, 1)), size=(595, 842))).read_bytes()
    entered, release = threading.Event(), threading.Event()

    def native_operation_in_flight():
        entered.set()
        assert release.wait(timeout=3)

    gdi.hooks[hook] = native_operation_in_flight
    with running_bridge() as address, ThreadPoolExecutor(max_workers=1) as clients:
        result = clients.submit(_submit, address, document)
        try:
            assert entered.wait(timeout=3)
            _, pending = response_groups(_post(address, packet(10)))
            identifier = pending[2]["job-id"][1][0]
            accepted, _ = response_groups(
                _post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),)))
            )
            assert accepted[2] == 0
            transfers = len(gdi.jobs[0].transfers) if gdi.jobs else 0
        finally:
            release.set()
        header, _ = result.result(timeout=3)
        assert header[2] == 0
        _, finished = _job(address, identifier)
        assert finished[2]["job-state"] == (0x23, [7])
        assert not windows.jobs
        if stage == "preparing":
            assert not gdi.jobs
        else:
            output = gdi.jobs[0]
            assert output.state == "cancelled"
            assert output.started_pages == 1
            assert len(output.transfers) == transfers + (1 if stage == "band" else 0)
            assert len(output.page_colors) <= 1
