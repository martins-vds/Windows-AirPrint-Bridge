"""Import-safe IPP probing, response inspection, and mDNS diagnostics."""

from __future__ import annotations

import argparse
import http.client
import json
import struct
import subprocess
import time
from contextlib import ExitStack, closing
from dataclasses import dataclass

import zeroconf
from zeroconf import ServiceStateChange

from .ipp import AttributeReader, IPPAttribute, _encode_text_attribute, parse_ipp_request
from .network import get_local_ip

TAG_NAMES = {
    0x21: "integer",
    0x22: "boolean",
    0x23: "enum",
    0x30: "octetString",
    0x31: "dateTime",
    0x32: "resolution",
    0x33: "rangeOfInteger",
    0x34: "begCollection",
    0x37: "endCollection",
    0x41: "textWithoutLanguage",
    0x42: "nameWithoutLanguage",
    0x44: "keyword",
    0x45: "uri",
    0x46: "uriScheme",
    0x47: "charset",
    0x48: "naturalLanguage",
    0x49: "mimeMediaType",
    0x4A: "memberAttrName",
}
DELIMITER_NAMES = {
    0: "reserved",
    1: "operation-attributes",
    2: "job-attributes",
    3: "end-of-attributes",
    4: "printer-attributes",
    5: "unsupported-attributes",
}
REQUIRED_ATTRIBUTES = (
    "printer-uri-supported",
    "uri-security-supported",
    "uri-authentication-supported",
    "printer-name",
    "printer-state",
    "printer-state-reasons",
    "document-format-supported",
    "color-supported",
    "print-color-mode-supported",
    "print-color-mode-default",
    "pwg-raster-document-type-supported",
    "printer-is-accepting-jobs",
    "operations-supported",
    "charset-supported",
    "natural-language-configured",
    "generated-natural-language-supported",
    "printer-make-and-model",
    "printer-uuid",
    "urf-supported",
    "pdl-override-supported",
    "printer-more-info",
    "copies-supported",
    "copies-default",
    "media-default",
    "media-supported",
    "sides-default",
    "sides-supported",
    "print-quality-default",
    "print-quality-supported",
    "pages-per-minute",
    "ipp-versions-supported",
)


@dataclass(frozen=True)
class IPPResponse:
    version: tuple[int, int]
    status: int
    request_id: int
    attributes: tuple[tuple[int, IPPAttribute], ...]
    document_size: int


def build_request(
    host: str,
    port: int = 631,
    *,
    version: tuple[int, int] = (2, 0),
    request_id: int = 42,
    all_attributes: bool = True,
) -> bytes:
    attributes = (
        _encode_text_attribute(0x47, "attributes-charset", "utf-8")
        + _encode_text_attribute(0x48, "attributes-natural-language", "en-us")
        + _encode_text_attribute(0x45, "printer-uri", f"ipp://{host}:{port}/ipp/print")
    )
    if all_attributes:
        attributes += _encode_text_attribute(0x44, "requested-attributes", "all")
    return struct.pack("!BBHi", *version, 0x000B, request_id) + b"\x01" + attributes + b"\x03"


def query_printer(
    host: str,
    port: int,
    *,
    version: tuple[int, int] = (2, 0),
    request_id: int = 42,
    all_attributes: bool = True,
) -> tuple[int, str | None, bytes]:
    request = build_request(host, port, version=version, request_id=request_id, all_attributes=all_attributes)
    with closing(http.client.HTTPConnection(host, port, timeout=10)) as connection:
        connection.request("POST", "/ipp/print", body=request, headers={"Content-Type": "application/ipp"})
        response = connection.getresponse()
        return response.status, response.getheader("Content-Type"), response.read()


def read_response(data: bytes) -> IPPResponse:
    _, status, request_id, major, minor = parse_ipp_request(data)
    reader = AttributeReader(data)
    attributes = tuple((reader.group, attribute) for attribute in reader)
    if reader.document_offset is None:
        raise ValueError("IPP response is truncated or missing end-of-attributes")
    return IPPResponse((major, minor), status, request_id, attributes, len(data) - reader.document_offset)


def _integer(data: bytes) -> str:
    return str(struct.unpack("!i", data)[0]) if len(data) == 4 else data.hex()


def _boolean(data: bytes) -> str:
    if len(data) != 1:
        return data.hex()
    return "true" if data[0] else "false"


def _range(data: bytes) -> str:
    if len(data) != 8:
        return data.hex()
    low, high = struct.unpack("!ii", data)
    return f"{low}-{high}"


def decode_value(tag: int, data: bytes) -> str:
    if 0x40 <= tag <= 0x4A:
        return data.decode("utf-8", errors="replace")
    decoder = {0x21: _integer, 0x23: _integer, 0x22: _boolean, 0x33: _range}.get(tag, bytes.hex)
    return decoder(data)


def _display_attribute(attribute: IPPAttribute) -> None:
    label = attribute.name or "+"
    tag = TAG_NAMES.get(attribute.tag, f"0x{attribute.tag:02X}")
    print(f"    {label} ({tag}) = {decode_value(attribute.tag, attribute.value)}")


def _display_groups(attributes: tuple[tuple[int, IPPAttribute], ...]) -> None:
    current_group = -1
    for group, attribute in attributes:
        if group != current_group:
            print(f"  === {DELIMITER_NAMES.get(group, f'unknown-0x{group:02X}')} ===")
            current_group = group
        _display_attribute(attribute)


def display_response(response: IPPResponse) -> None:
    print(f"IPP Version: {response.version[0]}.{response.version[1]}")
    print(f"Status Code: 0x{response.status:04X}")
    print(f"Request ID: {response.request_id}")
    _display_groups(response.attributes)
    print("  --- end-of-attributes ---")
    if response.document_size:
        print(f"  ({response.document_size} bytes of document data follow)")
    print(f"Total attributes: {sum(bool(attribute.name) for _, attribute in response.attributes)}")


def parse_response(data: bytes) -> IPPResponse:
    response = read_response(data)
    display_response(response)
    return response


def named_attributes(response: IPPResponse) -> dict[str, list[IPPAttribute]]:
    attributes: dict[str, list[IPPAttribute]] = {}
    name = ""
    for _, attribute in response.attributes:
        if attribute.name:
            name = attribute.name
        attributes.setdefault(name, []).append(attribute)
    return attributes


def _boolean_color(values: list[IPPAttribute]) -> bool:
    return any(value.tag == 0x22 and value.value in (b"\x00", b"\x01") for value in values)


def _print_check(name: str, present: bool, *, positive: str = "OK", negative: str = "MISSING") -> None:
    print(f"  {positive if present else negative}: {name}")


def display_checks(response: IPPResponse) -> None:
    attributes = named_attributes(response)
    print("AIRPRINT COMPLIANCE CHECKLIST")
    for name in REQUIRED_ATTRIBUTES:
        _print_check(name, name in attributes)
    formats = {value.value for value in attributes.get("document-format-supported", [])}
    _print_check("image/urf in document-format-supported", b"image/urf" in formats)
    valid_boolean = _boolean_color(attributes.get("color-supported", []))
    _print_check("color-supported boolean encoding", valid_boolean, negative="INVALID")


def _target(argv: list[str] | None, description: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("host", nargs="?", help="Printer bridge address (default: local LAN address)")
    parser.add_argument("port", nargs="?", type=int, default=631)
    arguments = parser.parse_args(argv)
    arguments.host = arguments.host or get_local_ip()
    return arguments


def _probe(arguments: argparse.Namespace, *, request_id: int = 42) -> IPPResponse:
    print(f"Target: {arguments.host}:{arguments.port}")
    status, content_type, data = query_printer(arguments.host, arguments.port, request_id=request_id)
    print(f"HTTP {status} | Content-Type: {content_type} | Size: {len(data)} bytes")
    if status != 200:
        raise ValueError(f"Unexpected HTTP status: {status}")
    return read_response(data)


def decode_main(argv: list[str] | None = None) -> int:
    arguments = _target(argv, "Decode the bridge's complete IPP capability response")
    try:
        response = _probe(arguments)
        display_response(response)
        display_checks(response)
        return int(response.status != 0)
    except (OSError, http.client.HTTPException, ValueError) as error:
        print(f"ERROR: {error}")
        return 1


def quick_main(argv: list[str] | None = None) -> int:
    arguments = _target(argv, "Quick AirPrint feature check")
    try:
        response = _probe(arguments, request_id=99)
        print(f"Response IPP version: {response.version[0]}.{response.version[1]}")
        attributes = named_attributes(response)
        for name in ("ipp-features-supported", "media-ready", "media-col-supported"):
            _print_check(name, name in attributes, positive="YES", negative="NO")
        features = {value.value for value in attributes.get("ipp-features-supported", [])}
        _print_check("airprint-1.8", b"airprint-1.8" in features, positive="YES", negative="NO")
        return int(response.status != 0)
    except (OSError, http.client.HTTPException, ValueError) as error:
        print(f"ERROR: {error}")
        return 1


def manual_print_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manually print a PDF to a real Windows printer")
    parser.add_argument("pdf_path", help="Path to the PDF to print")
    parser.add_argument("printer_name", help="Explicit Windows printer name")
    arguments = parser.parse_args(argv)
    from .windows import spool_to_printer

    spool_to_printer(arguments.pdf_path, arguments.printer_name)
    print("Successfully spooled to printer.")
    return 0


def _text(value: bytes | str | None) -> str:
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


def scan_services(duration: float = 5) -> list[dict]:
    found: list[dict] = []

    def on_state_change(zeroconf, service_type, name, state_change):
        if state_change == ServiceStateChange.Added:
            info = zeroconf.get_service_info(service_type, name)
            if info:
                found.append(
                    {
                        "name": name,
                        "type": service_type,
                        "server": info.server,
                        "port": info.port,
                        "addresses": info.parsed_addresses(),
                        "properties": {_text(key): _text(value) for key, value in info.properties.items()},
                    }
                )

    with ExitStack() as cleanup:
        connection = zeroconf.Zeroconf()
        cleanup.callback(connection.close)
        for service_type in ("_ipp._tcp.local.", "_universal._sub._ipp._tcp.local."):
            browser = zeroconf.ServiceBrowser(connection, service_type, handlers=[on_state_change])
            cleanup.callback(browser.cancel)
        time.sleep(duration)
    return found


def windows_summary() -> None:
    from .printers import get_default_printer

    address = get_local_ip()
    print(f"Local IP: {address}")
    print(f"Default Printer: {get_default_printer()}")
    print(f"Expected URI: ipp://{address}:631/ipp/print")
    ports = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, check=True).stdout
    print(f"UDP 5353 (mDNS): {':5353' in ports}")
    print(f"TCP 631 (IPP): {':631' in ports}")
    for name in ("IPP (TCP 631)", "mDNS (UDP 5353)"):
        result = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name=AirPrint Bridge - {name}"],
            capture_output=True,
            text=True,
            check=False,
        )
        status = (
            "Allowed"
            if result.returncode == 0
            else f"Not verified (exit {result.returncode}): {result.stdout} {result.stderr}"
        )
        print(f"Firewall {name}: {status}")


def diagnose_main(argv: list[str] | None = None) -> int:
    arguments = _target(argv, "Discover AirPrint bridges and inspect Windows network configuration")
    print("STEP 1: Scanning mDNS")
    for service in scan_services():
        print(json.dumps(service, indent=2))
    print("STEP 2: Testing IPP endpoint")
    result = decode_main([arguments.host, str(arguments.port)])
    print("STEP 3: Network & Configuration Summary")
    windows_summary()
    return result
