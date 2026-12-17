"""Diagnostic clients exercised against real loopback HTTP and IPP fixtures."""

import http.server
import re
import socket
import struct
import subprocess
import sys
import threading

import pytest
import zeroconf
from zeroconf import ServiceStateChange

from airprint import diagnostics
from tests.ipp_wire import response_groups
from tools import decode_ipp, diagnose, manual_print_pdf, quick_check


def attribute(tag, name, value):
    encoded = name.encode("ascii")
    return bytes([tag]) + struct.pack("!H", len(encoded)) + encoded + struct.pack("!H", len(value)) + value


def packet(attributes=b"", *, status=0, document=b""):
    return struct.pack("!BBHi", 2, 0, status, 42) + b"\x04" + attributes + b"\x03" + document


@pytest.fixture
def endpoint():
    class FixtureServer(http.server.HTTPServer):
        requests: list[tuple[str, str | None, bytes]]
        status: int
        payload: bytes

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            server = self.server
            assert isinstance(server, FixtureServer)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            server.requests.append((self.path, self.headers["Content-Type"], body))
            payload = server.payload
            if len(payload) >= 8:
                payload = body[:2] + payload[2:4] + body[4:8] + payload[8:]
            self.send_response(server.status)
            self.send_header("Content-Type", "application/ipp")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with FixtureServer(("127.0.0.1", 0), Handler) as server:
        server.requests = []
        server.status = 200
        server.payload = packet()
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
        thread.start()
        try:
            yield server, ["127.0.0.1", str(server.server_port)]
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("version,request_id,all_attributes", [((2, 0), 42, True), ((1, 1), 1, False)])
def test_query_sends_standards_compliant_request(endpoint, version, request_id, all_attributes):
    server, arguments = endpoint
    status, content_type, data = diagnostics.query_printer(
        arguments[0], int(arguments[1]), version=version, request_id=request_id, all_attributes=all_attributes
    )
    path, request_type, request = server.requests[0]
    header, groups = response_groups(request)
    assert header == (*version, 0x000B, request_id)
    expected = {
        "attributes-charset": (0x47, ["utf-8"]),
        "attributes-natural-language": (0x48, ["en-us"]),
        "printer-uri": (0x45, [f"ipp://127.0.0.1:{server.server_port}/ipp/print"]),
    }
    if all_attributes:
        expected["requested-attributes"] = (0x44, ["all"])
    assert groups == {1: expected}
    assert path == "/ipp/print" and request_type == "application/ipp"
    response = diagnostics.read_response(data)
    assert (status, content_type) == (200, "application/ipp")
    assert response.version == version and response.request_id == request_id


def test_query_defaults_request_complete_ipp20_attributes(endpoint):
    server, arguments = endpoint
    status, _, _ = diagnostics.query_printer(arguments[0], int(arguments[1]))
    header, groups = response_groups(server.requests[0][2])
    assert status == 200 and header[:3] == (2, 0, 0x000B)
    assert 0 < header[3] < 2**31
    assert groups[1]["requested-attributes"] == (0x44, ["all"])


def test_standalone_request_builder_defaults_to_the_standard_ipp_endpoint_and_all_attributes():
    header, groups = response_groups(diagnostics.build_request("bridge.local"))
    assert header[:3] == (2, 0, 0x000B)
    assert groups[1]["printer-uri"] == (0x45, ["ipp://bridge.local:631/ipp/print"])
    assert groups[1]["requested-attributes"] == (0x44, ["all"])


@pytest.mark.parametrize("main", [decode_ipp.main, quick_check.main])
def test_client_defaults_reach_the_local_lan_printer_on_ipp_port(endpoint, monkeypatch, main):
    server, _ = endpoint

    class ForwardedSocket(socket.socket):
        def connect(self, address):
            if address == ("192.0.2.10", 631):
                address = ("127.0.0.1", server.server_port)
            return super().connect(address)

    monkeypatch.setattr(socket, "socket", ForwardedSocket)
    assert main([]) == 0
    _, groups = response_groups(server.requests[0][2])
    assert groups[1]["printer-uri"] == (0x45, ["ipp://192.0.2.10:631/ipp/print"])


@pytest.mark.parametrize(
    "main,words",
    [
        (decode_ipp.main, {"decode", "ipp", "capability"}),
        (quick_check.main, {"quick", "airprint", "feature"}),
        (diagnose.main, {"discover", "airprint", "network"}),
    ],
)
def test_command_help_explains_its_purpose_and_local_address_default(main, words, capsys):
    with pytest.raises(SystemExit) as result:
        main(["--help"])
    assert result.value.code == 0
    displayed = set(re.findall(r"[\w-]+", capsys.readouterr().out.casefold()))
    assert words | {"host", "port", "local", "lan"} <= displayed


@pytest.mark.parametrize("command", ["decode_ipp", "diagnose", "quick_check", "manual_print_pdf"])
def test_published_module_commands_can_show_help_without_network_or_printing(command):
    result = subprocess.run(
        [sys.executable, "-m", f"tools.{command}", "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 0
    assert "usage:" in result.stdout.casefold()
    assert result.stderr == ""


def test_manual_print_help_identifies_real_hardware_and_requires_both_arguments(capsys):
    with pytest.raises(SystemExit) as result:
        manual_print_pdf.main(["--help"])
    assert result.value.code == 0
    words = set(re.findall(r"[\w-]+", capsys.readouterr().out.casefold()))
    assert {"real", "windows", "printer", "pdf_path", "printer_name"} <= words
    with pytest.raises(SystemExit) as result:
        manual_print_pdf.main([])
    assert result.value.code == 2
    error = capsys.readouterr().err
    assert "pdf_path" in error and "printer_name" in error


@pytest.mark.parametrize("main", [decode_ipp.main, quick_check.main, diagnose.main])
def test_command_rejects_a_nonnumeric_port_before_attempting_network_operations(main, capsys):
    with pytest.raises(SystemExit) as result:
        main(["127.0.0.1", "not-a-number"])
    assert result.value.code == 2
    assert "port" in capsys.readouterr().err.casefold()


@pytest.mark.parametrize("main", [decode_ipp.main, quick_check.main])
def test_client_reports_connection_failure_without_an_uncaught_exception(main, capsys):
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        arguments = ["127.0.0.1", str(bound.getsockname()[1])]
        assert main(arguments) == 1
    assert "error" in capsys.readouterr().out.casefold()


@pytest.mark.parametrize(
    "tag,data,expected",
    [
        (0x21, struct.pack("!i", -42), "-42"),
        (0x23, struct.pack("!i", 3), "3"),
        (0x21, b"\x01", "01"),
        (0x23, b"", ""),
        (0x22, b"\x00", "false"),
        (0x22, b"\x01", "true"),
        (0x22, b"", ""),
        (0x22, b"\x00\x01", "0001"),
        (0x33, struct.pack("!ii", -3, 99), "-3-99"),
        (0x33, b"\x00", "00"),
        (0x41, b"Office", "Office"),
        (0x49, b"image/urf", "image/urf"),
        (0x4A, b"media-size", "media-size"),
        (0x4B, b"\xff", "ff"),
        (0x40, b"\xff", "\ufffd"),
        (0x3F, b"\xff", "ff"),
        (0x50, b"\x01\xff", "01ff"),
    ],
)
def test_typed_values_are_displayed_without_hiding_raw_unknown_values(tag, data, expected):
    assert decode_ipp.decode_value(tag, data) == expected


def test_decoder_preserves_groups_multivalues_and_embedded_delimiters(capsys):
    values = (
        attribute(0x49, "document-format-supported", b"application/pdf")
        + attribute(0x49, "", b"image/urf")
        + b"\x08"
        + attribute(0x7F, "opaque", b"\x03\xff")
    )
    response = decode_ipp.parse_response(packet(values, document=b"document"))
    assert response.document_size == 8
    attrs = diagnostics.named_attributes(response)
    assert [item.value for item in attrs["document-format-supported"]] == [b"application/pdf", b"image/urf"]
    assert attrs["opaque"][0].value == b"\x03\xff"
    assert capsys.readouterr().out == (
        "IPP Version: 2.0\n"
        "Status Code: 0x0000\n"
        "Request ID: 42\n"
        "  === printer-attributes ===\n"
        "    document-format-supported (mimeMediaType) = application/pdf\n"
        "    + (mimeMediaType) = image/urf\n"
        "  === unknown-0x08 ===\n"
        "    opaque (0x7F) = 03ff\n"
        "  --- end-of-attributes ---\n"
        "  (8 bytes of document data follow)\n"
        "Total attributes: 2\n"
    )


def test_operation_group_is_identified_before_printer_attributes(capsys):
    attributes = attribute(0x47, "attributes-charset", b"utf-8") + b"\x04" + attribute(0x42, "printer-name", b"Office")
    data = packet(attributes)
    response = decode_ipp.parse_response(data[:8] + b"\x01" + data[9:])
    assert [group for group, _ in response.attributes] == [1, 4]
    output = capsys.readouterr().out.casefold()
    assert "operation-attributes" in output and "printer-attributes" in output


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x02\x00\x00\x00\x00\x00\x00",
        struct.pack("!BBHi", 2, 0, 0, 1),
        struct.pack("!BBHi", 2, 0, 0, 1) + b"\x04\x41\x00",
        struct.pack("!BBHi", 2, 0, 0, 1) + b"\x04\x41\x00\x10short\x03",
        packet(attribute(0x41, "name", b"value"))[:-2],
    ],
)
def test_incomplete_packets_are_not_reported_as_valid(data):
    with pytest.raises(ValueError) as error:
        diagnostics.read_response(data)
    assert any(word in str(error.value).casefold() for word in ("short", "truncat", "missing"))


@pytest.mark.parametrize("value", [b"\x00", b"\x01"])
def test_compliance_checks_real_attribute_names_values_and_boolean_tags(value, capsys):
    wire = (
        attribute(0x41, "printer-info", b"printer-name printer-state image/urf")
        + attribute(0x49, "document-format-supported", b"application/pdf")
        + attribute(0x49, "", b"image/urf")
        + attribute(0x22, "color-supported", value)
    )
    diagnostics.display_checks(diagnostics.read_response(packet(wire)))
    output = capsys.readouterr().out
    assert "compliance" in output.casefold() and "checklist" in output.casefold()
    assert "  MISSING: printer-name\n" in output
    assert "  MISSING: printer-state\n" in output
    assert "  OK: document-format-supported\n" in output
    assert "  OK: image/urf in document-format-supported\n" in output
    assert "  OK: color-supported boolean encoding\n" in output


@pytest.mark.parametrize(
    "color", [b"", attribute(0x21, "color-supported", b"\x00\x00\x00\x01"), attribute(0x22, "color-supported", b"\x02")]
)
def test_missing_or_mistyped_boolean_and_unrelated_urf_string_fail_checks(color, capsys):
    diagnostics.display_checks(diagnostics.read_response(packet(attribute(0x41, "info", b"image/urf") + color)))
    output = capsys.readouterr().out
    assert "  MISSING: image/urf in document-format-supported\n" in output
    assert "  INVALID: color-supported boolean encoding\n" in output


@pytest.mark.parametrize("main", [decode_ipp.main, quick_check.main])
@pytest.mark.parametrize("http_status,ipp_status", [(200, 0), (200, 0x0500), (503, 0)])
def test_client_exit_status_reflects_transport_and_printer_failures(endpoint, capsys, main, http_status, ipp_status):
    server, arguments = endpoint
    server.status = http_status
    server.payload = packet(status=ipp_status)
    assert main(arguments) == int(http_status != 200 or ipp_status != 0)
    output = capsys.readouterr().out
    assert f"HTTP {http_status}" in output
    assert f"{arguments[0]}:{arguments[1]}" in output
    if http_status != 200:
        assert "ERROR: Unexpected HTTP status: 503" in output


@pytest.mark.parametrize("main", [decode_ipp.main, quick_check.main])
def test_client_reports_malformed_http_payload(endpoint, main, capsys):
    server, arguments = endpoint
    server.payload = b"bad"
    assert main(arguments) == 1
    assert "ERROR:" in capsys.readouterr().out


def test_quick_client_reports_only_real_feature_values(endpoint, capsys):
    server, arguments = endpoint
    server.payload = packet(
        attribute(0x44, "ipp-features-supported", b"airprint-1.8")
        + attribute(0x44, "media-ready", b"iso_a4_210x297mm")
        + attribute(0x44, "media-col-supported", b"media-size")
    )
    assert quick_check.main(arguments) == 0
    output = capsys.readouterr().out
    assert re.search(r"\bversion\s*:\s*2\.0\b", output, re.I)
    assert "  YES: ipp-features-supported\n" in output
    assert "  YES: airprint-1.8\n" in output
    assert "  YES: media-ready\n" in output
    assert "  YES: media-col-supported\n" in output


def test_quick_client_marks_absent_features_as_negative(endpoint, capsys):
    assert quick_check.main(endpoint[1]) == 0
    output = capsys.readouterr().out
    for name in ("ipp-features-supported", "media-ready", "media-col-supported", "airprint-1.8"):
        row = re.search(r"^\s*(yes|no)\s*:\s*" + re.escape(name) + r"\s*$", output, re.I | re.M)
        assert row is not None and row[1].casefold() == "no"


@pytest.fixture
def discovery_network(monkeypatch):
    info = zeroconf.ServiceInfo(
        "_ipp._tcp.local.",
        "Office._ipp._tcp.local.",
        addresses=[socket.inet_aton("192.0.2.10")],
        port=631,
        properties={b"ty": b"Canon", b"empty": None, b"unicode": b"caf\xc3\xa9", b"opaque": b"\xff"},
        server="workstation.local.",
    )

    class Connection:
        closed = False

        def __init__(self):
            self.available: set[tuple[str, str]] = set()

        def get_service_info(self, service_type, name):
            assert not self.closed
            if (service_type, name) not in self.available:
                return None
            return zeroconf.ServiceInfo(
                service_type,
                name,
                addresses=info.addresses,
                port=info.port,
                properties=info.properties,
                server=info.server,
            )

        def close(self):
            assert all(browser.cancelled for browser in browsers)
            self.closed = True

    connection = Connection()

    class Browser:
        cancelled = False

        def __init__(self, zeroconf, service_type, handlers):
            assert zeroconf is connection and not connection.closed
            browsers.append(self)
            for name, state in (
                (info.name, ServiceStateChange.Added),
                ("Vanished." + service_type, ServiceStateChange.Added),
                (info.name, ServiceStateChange.Removed),
            ):
                if name == info.name:
                    if state == ServiceStateChange.Added:
                        connection.available.add((service_type, name))
                    else:
                        connection.available.discard((service_type, name))
                for handler in handlers:
                    handler(zeroconf=connection, service_type=service_type, name=name, state_change=state)

        def cancel(self):
            assert not self.cancelled
            self.cancelled = True

    browsers: list[Browser] = []

    def sleep(duration):
        if duration < 0:
            raise ValueError("sleep length must be non-negative")

    monkeypatch.setattr(zeroconf, "Zeroconf", lambda: connection)
    monkeypatch.setattr(zeroconf, "ServiceBrowser", Browser)
    monkeypatch.setattr(diagnostics.time, "sleep", sleep)
    yield connection
    assert connection.closed


def test_mdns_scan_returns_decoded_services_and_closes_browsers(discovery_network):
    found = diagnostics.scan_services(0)
    assert {record["type"] for record in found} == {"_ipp._tcp.local.", "_universal._sub._ipp._tcp.local."}
    for record in found:
        assert (record["name"], record["server"], record["port"], record["addresses"], record["properties"]) == (
            "Office._ipp._tcp.local.",
            "workstation.local.",
            631,
            ["192.0.2.10"],
            {"ty": "Canon", "empty": "None", "unicode": "caf\u00e9", "opaque": "\ufffd"},
        )


def test_mdns_scan_error_also_cancels_browsers_and_closes_connection(discovery_network):
    with pytest.raises(ValueError, match="non-negative"):
        diagnostics.scan_services(-1)


def test_windows_summary_and_combined_diagnostic_command(
    endpoint, discovery_network, printer_system, monkeypatch, capsys
):
    def command(arguments, *, capture_output, text, check):
        assert capture_output and text
        command = [argument.casefold() for argument in arguments]
        if command == ["netstat", "-ano"]:
            assert check
            return subprocess.CompletedProcess(arguments, 0, stdout="TCP 0.0.0.0:631 LISTENING\nUDP 0.0.0.0:5353\n")
        assert command[:5] == ["netsh", "advfirewall", "firewall", "show", "rule"] and not check
        if "TCP 631" in arguments[5]:
            return subprocess.CompletedProcess(arguments, 0, stdout="Enabled: Yes", stderr="")
        return subprocess.CompletedProcess(arguments, 1, stdout="No rules match", stderr="")

    monkeypatch.setattr(subprocess, "run", command)
    assert diagnose.main(endpoint[1]) == 0
    output = capsys.readouterr().out
    assert "STEP 1: Scanning mDNS" in output and '"name": "Office._ipp._tcp.local."' in output
    assert "STEP 2: Testing IPP endpoint" in output and "Status Code: 0x0000" in output
    assert "STEP 3: Network & Configuration Summary" in output and "Default Printer: Canon" in output
    assert "Local IP: 192.0.2.10" in output and "ipp://192.0.2.10:631/ipp/print" in output
    assert "UDP 5353 (mDNS): True" in output and "TCP 631 (IPP): True" in output
    assert "Firewall IPP (TCP 631): Allowed" in output
    assert "Firewall mDNS (UDP 5353): Not verified (exit 1): No rules match" in output
