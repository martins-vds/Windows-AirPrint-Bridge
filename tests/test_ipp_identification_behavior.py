"""Identify through a real notifier process, without claiming physical hardware."""

import http.client
import json
import locale
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import airprint_bridge as bridge
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_client_negotiation import Client
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.fixture
def notifier(monkeypatch, tmp_path):
    from airprint.identification import Identification

    script = tmp_path / "notifier.py"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as output:\n"
        "    output.write(json.dumps({key: os.environ[key] for key in "
        "('AIRPRINT_PRINTER', 'AIRPRINT_IDENTIFY_ACTIONS', 'AIRPRINT_IDENTIFY_MESSAGE')}) + '\\n')\n"
    )
    output = tmp_path / "notifications.jsonl"
    now = [100.0]
    configured = {
        "printer_identification": {"command": [sys.executable, str(script), str(output)], "actions": ["sound"]}
    }
    identification = Identification.from_config(configured, clock=lambda: now[0])
    monkeypatch.setattr(bridge.IPPRequestHandler, "identification", identification)
    return output, now, script


def identify(address, attributes=()):
    return response_groups(_post(address, packet(0x3C, operation_attributes=attributes)))[0][2]


def notifications(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_negotiated_identification_delivers_the_literal_message_and_throttles_repeats(running_bridge, notifier, caplog):
    output, now, _ = notifier
    with running_bridge() as address:
        client = Client(address)
        assert 0x3C in client.values("operations-supported", 0x23)
        actions = client.values("identify-actions-supported", 0x44)
        assert actions == ["sound"]
        defaults = client.values("identify-actions-default", 0x44)
        assert defaults == actions
        message = "Which printer? ; & echo not-a-command"
        assert identify(address, (("identify-actions", actions[0], 0x44), ("message", message, 0x41))) == 0
        assert notifications(output) == [
            {"AIRPRINT_PRINTER": "Canon", "AIRPRINT_IDENTIFY_ACTIONS": "sound", "AIRPRINT_IDENTIFY_MESSAGE": message}
        ]
        assert identify(address) == 0x0507
        assert any("limited" in message.casefold() and "five seconds" in message for message in caplog.messages)
        assert len(notifications(output)) == 1
        now[0] += 5
        assert identify(address) == 0
        assert notifications(output)[1] == {
            "AIRPRINT_PRINTER": "Canon",
            "AIRPRINT_IDENTIFY_ACTIONS": ",".join(defaults),
            "AIRPRINT_IDENTIFY_MESSAGE": "Identify Canon",
        }


@pytest.mark.parametrize(
    "attributes,status",
    [
        ((("identify-actions", "display", 0x44),), 0x040B),
        ((("identify-actions", "sound", 0x41),), 0x0400),
        ((("message", "x" * 128, 0x41),), 0x0400),
        ((("message", "\u00e9" * 64, 0x41),), 0x0400),
    ],
)
def test_invalid_identification_never_invokes_the_notifier(running_bridge, notifier, attributes, status, caplog):
    output, _, _ = notifier
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(0x3C, operation_attributes=attributes)))
        assert header[2] == status
        if status == 0x040B:
            assert groups[5]["identify-actions"] == (0x44, ["display"])
    assert not output.exists()
    if status == 0x040B:
        assert any("identification action" in message.casefold() for message in caplog.messages)
    elif attributes[0][0] == "message":
        assert any("message" in message.casefold() and "127" in message for message in caplog.messages)


def test_a_failed_notifier_is_not_successfully_identified(running_bridge, notifier, caplog):
    output, _, script = notifier
    script.write_text(
        "import sys\n"
        "sys.stdout.buffer.write(b'notification 123\\xff\\n')\n"
        "sys.stderr.buffer.write(b'panel is disconnected\\xff\\n')\n"
        "raise SystemExit(7)\n"
    )
    with running_bridge() as address:
        assert identify(address) == 0x0500
    assert not output.exists()
    assert any("panel is disconnected\ufffd" in message for message in caplog.messages)
    assert any("notification 123\ufffd" in message for message in caplog.messages)
    assert any("Canon" in message and "status 7" in message for message in caplog.messages)


def test_notifier_diagnostics_remain_utf8_in_a_non_utf8_process_locale(notifier, caplog):
    from airprint.identification import Identification
    from airprint.requests import Request

    _, _, script = notifier
    script.write_text(
        "import sys\nsys.stderr.buffer.write(b'caf\\xc3\\xa9 panel is disconnected\\n')\nraise SystemExit(7)\n"
    )
    identification = Identification.from_config(
        {"printer_identification": {"command": [sys.executable, str(script)], "actions": ["sound"]}}
    )
    assert identification is not None
    previous = locale.setlocale(locale.LC_CTYPE)
    try:
        locale.setlocale(locale.LC_CTYPE, "C")
        with pytest.raises(subprocess.CalledProcessError):
            identification.identify(Request.parse(packet(0x3C)), "Canon")
    finally:
        locale.setlocale(locale.LC_CTYPE, previous)
    assert any("caf\u00e9 panel is disconnected" in message for message in caplog.messages)


def test_a_notifier_that_does_not_finish_within_its_deadline_is_not_successfully_identified(
    running_bridge, notifier, caplog
):
    output, _, script = notifier
    script.write_text(
        "import sys, time\nprint('waiting for the printer panel', file=sys.stderr, flush=True)\ntime.sleep(5.5)\n"
    )
    with running_bridge() as address:
        connection = http.client.HTTPConnection(address[0], address[1], timeout=10)
        try:
            connection.request("POST", "/ipp/print", body=packet(0x3C))
            header, _ = response_groups(connection.getresponse().read())
            assert header[2] == 0x0500
        finally:
            connection.close()
    assert not output.exists()
    assert "waiting for the printer panel" in caplog.text


@pytest.mark.parametrize("message", ["x" * 127, "\u00e9" * 63 + "!"])
def test_a_notifier_receives_messages_up_to_the_utf8_byte_limit_without_truncation(running_bridge, notifier, message):
    output, _, _ = notifier
    with running_bridge() as address:
        assert identify(address, (("message", message, 0x41),)) == 0
    assert notifications(output)[0]["AIRPRINT_IDENTIFY_MESSAGE"] == message


def test_language_qualified_identification_delivers_the_decoded_utf8_message(running_bridge, notifier):
    output, _, _ = notifier
    with running_bridge() as address:
        assert identify(address, (("message", b"\x00\x02en\x00\x08Find \xe5\x90\x8d", 0x35),)) == 0
    assert notifications(output)[0]["AIRPRINT_IDENTIFY_MESSAGE"] == "Find \u540d"


@pytest.mark.parametrize(
    "printer,message",
    [
        ("\u540d" * 60, "Identify " + "\u540d" * 39),
        ("\u00e9" * 59 + "X more", "Identify " + "\u00e9" * 59),
    ],
)
def test_identification_without_a_message_handles_long_unicode_printer_names(notifier, printer, message):
    from airprint.identification import Identification
    from airprint.requests import Request

    output, _, script = notifier
    identification = Identification.from_config(
        {"printer_identification": {"command": [sys.executable, str(script), str(output)], "actions": ["sound"]}}
    )
    assert identification is not None
    identification.identify(Request.parse(packet(0x3C)), printer)
    assert notifications(output) == [
        {"AIRPRINT_PRINTER": printer, "AIRPRINT_IDENTIFY_ACTIONS": "sound", "AIRPRINT_IDENTIFY_MESSAGE": message}
    ]


def test_a_second_identification_is_busy_even_after_the_cooldown_if_the_notifier_is_still_running(
    running_bridge, notifier, caplog
):
    output, now, script = notifier
    entered, release = output.with_suffix(".started"), output.with_suffix(".release")
    script.write_text(
        "from pathlib import Path\nimport sys, time\n"
        "path = Path(sys.argv[1])\n"
        "path.with_suffix('.started').write_text('started')\n"
        "while not path.with_suffix('.release').exists(): time.sleep(0.01)\n" + script.read_text()
    )
    with running_bridge() as address, ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(identify, address)
        try:
            deadline = time.monotonic() + 4
            while not entered.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert entered.exists(), "The real notifier process did not start"
            now[0] += 5
            assert identify(address) == 0x0507
            assert any("already in progress" in message.casefold() for message in caplog.messages)
        finally:
            release.write_text("released")
        assert first.result(timeout=3) == 0
    assert len(notifications(output)) == 1


def test_unconfigured_identification_is_not_advertised_or_accepted(running_bridge, caplog):
    with running_bridge() as address:
        client = Client(address)
        assert 0x3C not in client.values("operations-supported", 0x23)
        assert identify(address) == 0x0501
        assert client.capabilities["identify-actions-supported"] == (0x13, [None])
        assert client.capabilities["identify-actions-default"] == (0x13, [None])
    assert any("identify-printer" in message.casefold() and "not configured" in message for message in caplog.messages)


@pytest.mark.parametrize(
    "specification",
    [
        [],
        {},
        {"command": ["relative.exe"], "actions": ["sound"]},
        {"command": [], "actions": ["sound"]},
        {"command": [42], "actions": ["sound"]},
        {"command": [sys.executable], "actions": []},
        {"command": [sys.executable], "actions": ["none"]},
        {"command": [sys.executable], "actions": ["sound", "sound"]},
        {"command": [sys.executable], "actions": "sound"},
    ],
)
def test_invalid_notifier_configuration_cannot_advertise_identification(specification):
    from airprint.identification import Identification

    with pytest.raises(ValueError, match="printer_identification"):
        Identification.from_config({"printer_identification": specification})


def test_a_missing_notifier_cannot_advertise_identification(tmp_path):
    from airprint.identification import Identification

    with pytest.raises(ValueError, match="printer_identification"):
        Identification.from_config(
            {"printer_identification": {"command": [str(tmp_path / "missing.exe")], "actions": ["sound"]}}
        )
