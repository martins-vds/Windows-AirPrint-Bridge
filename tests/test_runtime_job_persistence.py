"""Exercise configured startup through a real loopback IPP listener."""

import http.client
import json
import threading

from airprint import runtime
from airprint.server import ThreadedIPPServer
from tests.runtime_fakes import start_call
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_printing_behavior import print_device as print_device


def test_runtime_preserves_jobs_across_restart_and_applies_configured_transport_limits(
    printer_system, print_device, pdf_document, monkeypatch
):
    _, _, config = printer_system
    maximum = 16 * 1024
    config.write_text(json.dumps({"max_request_bytes": maximum, "max_tracked_jobs": 1}))
    bound = threading.Event()
    listeners = []

    def loopback_listener(address, handler, **options):
        listener = ThreadedIPPServer(("127.0.0.1", 0), handler, **options)
        listeners.append(listener)
        bound.set()
        return listener

    monkeypatch.setattr(runtime, "ThreadedIPPServer", loopback_listener)
    identifier = None
    for restart in (False, True):
        bound.clear()
        stop = threading.Event()
        running = start_call(runtime.main, stop)
        try:
            assert bound.wait(timeout=3)
            address = ("127.0.0.1", listeners[-1].server_address[1])
            if restart:
                status, saved = _job(address, identifier)
                assert status[2] == 0
                assert saved[2]["job-name"] == (0x42, ["Retained invoice"])
                assert saved[2]["job-originating-user-name"] == (0x42, ["alice"])
                assert saved[2]["job-state"] == (0x23, [3])
                assert _submit(address, pdf_document)[0][2] == 0x0507
            else:
                accepted, submitted = _submit(address, pdf_document, name="Retained invoice")
                assert accepted[2] == 0
                identifier = submitted[2]["job-id"][1][0]
            connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
            try:
                oversized = packet(4) + b"x" * maximum
                connection.request("POST", "/ipp/print", body=oversized, headers={"Content-Type": "application/ipp"})
                response = connection.getresponse()
                assert response.status == 413
                response.read()
            finally:
                connection.close()
        finally:
            stop.set()
            running.result(timeout=3)
