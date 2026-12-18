"""Native network server for explicitly isolated PWG discovery/document testing."""

import http.client
import json
import os
import threading
import time
from pathlib import Path

import pytest

from airprint import runtime
from tests.ipp_wire import response_groups
from tests.runtime_fakes import start_call
from tests.test_ipp_conformance import packet
from tests.test_printing_behavior import print_device as print_device


@pytest.fixture(autouse=True)
def offline_network():
    if os.readlink("/proc/self/ns/net") == os.environ["AIRPRINT_ORIGINAL_NETNS"]:
        raise RuntimeError("The external server must not use the host network namespace")
    yield


def test_isolated_native_network_server(print_device):
    spooler, device, _, config = print_device
    spooler.forms = [(9, {"x": 2100, "y": 2970}, "A4"), (1, {"x": 2159, "y": 2794}, "Letter")]
    device.completion_delay_seconds = 2
    config.write_text(
        json.dumps(
            {
                "printer_media_ready": [
                    {"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "stationery"}
                ],
            }
        )
    )
    state = Path(os.environ["AIRPRINT_NETWORK_STATE"])
    stop = threading.Event()
    running = start_call(runtime.main, stop)
    deadline = time.monotonic() + 60
    try:
        while True:
            if running.done():
                running.result()
                raise RuntimeError("Network server stopped before becoming ready")
            connection = http.client.HTTPConnection("127.0.0.1", 631, timeout=1)
            try:
                connection.request("POST", "/ipp/print", body=packet(11))
                response = connection.getresponse()
                header, attributes = response_groups(response.read())
                assert response.status == 200 and header[2] == 0
                uri = attributes[4]["printer-more-info"][1][0]
                assert isinstance(uri, str) and uri.isascii() and uri.startswith("https://")
                break
            except (ConnectionRefusedError, TimeoutError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
            finally:
                connection.close()
        (state / "server-ready").write_text(str(config.with_name("airprint-tls") / "certificate.pem"))
        deadline = time.monotonic() + 600
        while not (state / "stop-server").exists():
            if running.done():
                running.result()
                raise RuntimeError("Network server stopped during external testing")
            if time.monotonic() >= deadline:
                raise TimeoutError("External network tests did not stop their server")
            time.sleep(0.1)
    finally:
        stop.set()
        running.result(timeout=10)
