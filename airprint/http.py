"""HTTP transport and IPP operation dispatch."""

from __future__ import annotations

import html
import re
import ssl
from datetime import timezone
from email.message import Message
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler
from io import BufferedIOBase
from typing import ClassVar
from urllib.parse import urlsplit

from .identification import Identification
from .ipp import (
    build_ipp_response,
    parse_ipp_request,
)
from .jobs import DocumentSpooler
from .limits import ResourceLimitExceeded, check_budget
from .operations import process_ipp
from .resources import printer_icon
from .server import ThreadedIPPServer as ThreadedIPPServer
from .settings import (
    IPP_OP_PRINT_JOB,
    IPP_STATUS_BAD_REQUEST,
    logger,
)
from .windows import spool_to_printer


def _read_exact(stream: BufferedIOBase, size: int) -> bytes:
    if size < 0:
        raise ValueError("Negative HTTP body length")
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated HTTP body")
    return data


def _chunk_line(stream: BufferedIOBase, maximum: int = 65536) -> bytes:
    line = stream.readline(maximum + 1)
    check_budget(len(line), maximum, "HTTP chunk line")
    return line


def _chunk_size(stream: BufferedIOBase) -> int:
    line = _chunk_line(stream)
    if not line:
        raise ValueError("Truncated chunk header")
    size = int(line.partition(b";")[0].strip(), 16)
    if size < 0:
        raise ValueError("Negative HTTP chunk size")
    return size


def _discard_trailers(stream: BufferedIOBase) -> None:
    remaining = 65536
    while True:
        line = _chunk_line(stream, remaining)
        remaining -= len(line)
        if line in (b"\r\n", b"\n"):
            return
        if not line:
            raise ValueError("Truncated HTTP chunk trailers")


def _read_chunked(stream: BufferedIOBase, maximum: int) -> bytes:
    body = bytearray()
    while True:
        size = _chunk_size(stream)
        check_budget(len(body) + size, maximum, "HTTP request body")
        if size == 0:
            _discard_trailers(stream)
            return bytes(body)
        body.extend(_read_exact(stream, size))
        if _read_exact(stream, 2) != b"\r\n":
            raise ValueError("Invalid HTTP chunk terminator")


def _valid_host(value: str) -> bool:
    if re.search(r"^$|[\s/@?#\\]|:$", value):
        return False
    try:
        parsed = urlsplit("//" + value)
        return parsed.hostname is not None and parsed.port != 0
    except ValueError:
        return False


def _valid_request_host(headers: Message[str, str]) -> bool:
    hosts = headers.get_all("Host", [])
    return len(hosts) == 1 and _valid_host(hosts[0])


def _unmodified(value: str | None, modified: int) -> bool:
    if value is None:
        return False
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return date.timestamp() >= modified
    except (ValueError, TypeError, OverflowError):
        return False


class IPPRequestHandler(BaseHTTPRequestHandler):
    server: ThreadedIPPServer
    printer_name: str = ""
    host_ip: str = "127.0.0.1"
    protocol_version = "HTTP/1.1"
    spooler: ClassVar[DocumentSpooler] = staticmethod(spool_to_printer)
    identification: ClassVar[Identification | None] = None

    def log_message(self, fmt: str, *args: object) -> None:
        logger.info("HTTP  %s  %s", self.address_string(), fmt % args)

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        return self._validate_request_headers()

    def _validate_request_headers(self) -> bool:
        if not self.headers.get_all("Host", []) and self.request_version == "HTTP/1.0":
            return True
        if _valid_request_host(self.headers):
            return self._negotiate_tls()
        logger.warning("HTTP request from %s has a missing or invalid Host", self.client_address)
        self.send_error(400, "A single valid Host header is required")
        return False

    def _tls_upgrade_requested(self) -> bool:
        if isinstance(self.connection, ssl.SSLSocket):
            return False
        connection = {value.strip().lower() for value in self.headers.get("Connection", "").split(",")}
        protocols = {value.strip().lower() for value in self.headers.get("Upgrade", "").split(",")}
        return "upgrade" in connection and "tls/1.0" in protocols

    def _negotiate_tls(self) -> bool:
        if not self._tls_upgrade_requested():
            return True
        if self.server.tls_context is None:
            self.send_error(501, "TLS upgrade is unavailable")
            return False
        self.send_response(101, "Switching Protocols")
        self.send_header("Connection", "Upgrade")
        self.send_header("Upgrade", "TLS/1.0, HTTP/1.1")
        self.end_headers()
        self.wfile.flush()
        self.rfile.close()
        self.wfile.close()
        self.connection = self.server.upgrade_connection(self.connection)
        self.request = self.connection
        self.connection.do_handshake()
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb")
        return True

    def do_OPTIONS(self) -> None:
        self.send_response(200)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self) -> bytes:
        maximum = self.server.limits.max_request_bytes
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            return _read_chunked(self.rfile, maximum)
        size = int(self.headers.get("Content-Length", 0))
        check_budget(size, maximum, "HTTP request body")
        return _read_exact(self.rfile, size)

    def _read_request(self) -> tuple[bytes, tuple[int, int, int, int, int]] | None:
        try:
            raw = self._read_body()
            return raw, parse_ipp_request(raw)
        except ResourceLimitExceeded as error:
            logger.warning("Oversized IPP request from %s: %s", self.client_address, error)
            self.send_error(413, str(error))
        except (ValueError, OSError):
            logger.warning("Malformed IPP request from %s", self.client_address, exc_info=True)
            self.close_connection = True
            if not self.server.stopping:
                self._send_ipp_error(0, IPP_STATUS_BAD_REQUEST)
        return None

    def do_POST(self) -> None:
        request = self._read_request()
        if request is None:
            return
        raw, (_, operation, request_id, major, minor) = request
        logger.info("IPP %d.%d operation=0x%04X request-id=%d", major, minor, operation, request_id)
        if operation in (IPP_OP_PRINT_JOB, 6, 0x3B):
            self._handle_print_job(raw, request_id, major, minor)
            return
        self._process(raw)

    def do_GET(self) -> None:
        modified = self.server.started_at
        if _unmodified(self.headers.get("If-Modified-Since"), modified):
            self.send_response(304)
            self.send_header("Last-Modified", formatdate(modified, usegmt=True))
            self.end_headers()
            return
        safe_name = html.escape(self.printer_name)
        body = (
            "<html><body>"
            "<h1>AirPrint Bridge</h1>"
            f"<p>Printer: <strong>{safe_name}</strong></p>"
            "<p>IPP endpoint: <code>POST /ipp/print</code></p>"
            "</body></html>"
        ).encode()
        self.send_response(200)
        content_type = "text/html; charset=utf-8"
        if urlsplit(self.path).path == "/icon.png":
            body, content_type = printer_icon(), "image/png"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Last-Modified", formatdate(modified, usegmt=True))
        self.end_headers()
        self.wfile.write(body)

    def _handle_print_job(self, raw: bytes, request_id: int, major: int, minor: int) -> None:
        try:
            with self.server.printing(self.connection) as accepted:
                if not accepted:
                    logger.info("Print-Job #%d not started: server stopping", request_id)
                    self.close_connection = True
                    return
                self._process(raw)
        finally:
            self.close_connection = self.close_connection or self.server.stopping

    def _process(self, raw: bytes) -> None:
        self._send_raw_ipp(
            process_ipp(
                raw,
                self.printer_name,
                self.host_ip,
                self.server.jobs,
                self.spooler,
                self.server.limits,
                secure=isinstance(self.connection, ssl.SSLSocket),
                tls_enabled=self.server.tls_context is not None,
                port=self.server.server_port,
                identification=self.identification,
            )
        )

    def _send_raw_ipp(self, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/ipp")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_ipp_error(self, request_id: int, status: int) -> None:
        self._send_raw_ipp(build_ipp_response(request_id, status))
