"""Explicit external PWG protocol suite over a real isolated IPPS listener.

Run separately with IPP_EVERYWHERE_TEST and IPPTOOL pointing to the pinned
official test file and a CUPS ipptool executable. No physical printer is used.
"""

import json
import os
import subprocess
from pathlib import Path

from airprint.tls import server_context
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_official_ipp_everywhere_protocol_suite(running_bridge, print_device, tmp_path):
    _, device, _, config = print_device
    device.completion_delay_seconds = 2.0
    configuration = os.environ.get(
        "IPP_CONFORMANCE_CONFIG",
        json.dumps(
            {"printer_media_ready": [{"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "stationery"}]}
        ),
    )
    config.write_text(configuration)
    executable = os.environ["IPPTOOL"]
    suite = Path(os.environ["IPP_EVERYWHERE_TEST"]).resolve(strict=True)
    home = tmp_path / "cups-client"
    home.mkdir()
    (home / "client.conf").write_text("SSLOptions MinTLS1.2 MaxTLS1.2\n", encoding="ascii")
    context = server_context({}, "127.0.0.1")
    environment = {
        **os.environ,
        "HOME": str(home),
        "CUPS_SERVERROOT": str(home),
        "USER": "protocol-test",
        "LOGNAME": "protocol-test",
    }
    output = Path(".static-analysis")
    output.mkdir(exist_ok=True)
    transcript = Path(os.environ.get("IPP_CONFORMANCE_LOG", str(output / "ipp-everywhere-protocol.log")))
    with running_bridge(tls_context=context) as address, transcript.open("w", encoding="utf-8") as stream:
        uri = f"ipps://{address[0]}:{address[1]}/ipp/print"
        result = subprocess.run(
            [
                *json.loads(os.environ.get("IPPTOOL_PREFIX", "[]")),
                executable,
                "-tIv",
                "-T",
                "10",
                "-d",
                "STRICT=1",
                "-d",
                "IPP_EVERYWHERE_SERVER=1",
                uri,
                str(suite),
            ],
            text=True,
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=180,
            env=environment,
        )
    assert result.returncode == 0, transcript.read_text(encoding="utf-8")
