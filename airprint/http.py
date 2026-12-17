"""HTTP transport and IPP operation dispatch."""

from __future__ import annotations

import html
from http.server import BaseHTTPRequestHandler
from io import BufferedIOBase

from .capabilities import _build_printer_attributes
from .ipp import (
    _encode_enum_attribute,
    _encode_integer_attribute,
    _encode_text_attribute,
    build_ipp_response,
    parse_ipp_request,
)
from .jobs import InvalidPrintJob, spool_job
from .limits import ResourceLimitExceeded, check_budget
from .server import ThreadedIPPServer as ThreadedIPPServer
from .settings import (
    IPP_OP_CANCEL_JOB,
    IPP_OP_GET_JOB_ATTRIBUTES,
    IPP_OP_GET_JOBS,
    IPP_OP_GET_PRINTER_ATTRIBUTES,
    IPP_OP_PRINT_JOB,
    IPP_OP_VALIDATE_JOB,
    IPP_PORT,
    IPP_STATUS_BAD_REQUEST,
    IPP_STATUS_INTERNAL_ERROR,
    IPP_STATUS_OK,
    IPP_STATUS_TOO_LARGE,
    IPP_TAG_JOB,
    IPP_TAG_KEYWORD,
    IPP_TAG_URI,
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


class IPPRequestHandler(BaseHTTPRequestHandler):
    server: ThreadedIPPServer
    printer_name: str = ""
    host_ip: str = "127.0.0.1"
    protocol_version = "HTTP/1.1"
    spooler = staticmethod(spool_to_printer)

    def log_message(self, fmt: str, *args: object) -> None:
        logger.info("HTTP  %s  %s", self.address_string(), fmt % args)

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
        if operation == IPP_OP_PRINT_JOB:
            self._handle_print_job(raw, request_id, major, minor)
            return
        operations = {
            IPP_OP_VALIDATE_JOB: self._handle_validate_job,
            IPP_OP_CANCEL_JOB: self._handle_cancel_job,
            IPP_OP_GET_JOBS: self._handle_get_jobs,
            IPP_OP_GET_JOB_ATTRIBUTES: self._handle_get_job_attributes,
            IPP_OP_GET_PRINTER_ATTRIBUTES: self._handle_get_printer_attributes,
        }
        handler = operations.get(operation)
        if handler is None:
            logger.warning("Unsupported IPP operation 0x%04X", operation)
            self._send_ipp_error(request_id, IPP_STATUS_BAD_REQUEST)
            return
        handler(request_id, major, minor)

    def do_GET(self) -> None:
        safe_name = html.escape(self.printer_name)
        body = (
            "<html><body>"
            "<h1>AirPrint Bridge</h1>"
            f"<p>Printer: <strong>{safe_name}</strong></p>"
            "<p>IPP endpoint: <code>POST /ipp/print</code></p>"
            "</body></html>"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_print_job(self, raw: bytes, request_id: int, major: int, minor: int) -> None:
        try:
            with self.server.printing(self.connection) as accepted:
                if not accepted:
                    logger.info("Print-Job #%d not started: server stopping", request_id)
                    self.close_connection = True
                    return
                self._spool_print_job(raw, request_id, major, minor)
        finally:
            self.close_connection = self.close_connection or self.server.stopping

    def _spool_print_job(self, raw: bytes, request_id: int, major: int, minor: int) -> None:
        try:
            spool_job(raw, self.printer_name, self.spooler, limits=self.server.limits)
        except ResourceLimitExceeded as error:
            logger.warning("Print-Job #%d exceeds its resource budget: %s", request_id, error)
            self._send_ipp_error(request_id, IPP_STATUS_TOO_LARGE)
            return
        except InvalidPrintJob:
            logger.warning("Print-Job has no document", exc_info=True)
            self._send_ipp_error(request_id, IPP_STATUS_BAD_REQUEST)
            return
        except Exception:
            logger.exception("Spooling failed")
            self._send_ipp_error(request_id, IPP_STATUS_INTERNAL_ERROR)
            return
        attributes = (
            bytes([IPP_TAG_JOB])
            + _encode_integer_attribute("job-id", request_id)
            + _encode_text_attribute(
                IPP_TAG_URI, "job-uri", f"ipp://{self.host_ip}:{IPP_PORT}/ipp/print/job/{request_id}"
            )
            + _encode_enum_attribute("job-state", 9)
        )
        self._send_raw_ipp(build_ipp_response(request_id, IPP_STATUS_OK, attributes, major, minor))
        logger.info("Print-Job #%d spooled successfully", request_id)

    def _handle_empty_operation(self, request_id: int, major: int, minor: int) -> None:
        self._send_raw_ipp(build_ipp_response(request_id, IPP_STATUS_OK, version_major=major, version_minor=minor))

    _handle_validate_job = _handle_empty_operation
    _handle_get_jobs = _handle_empty_operation
    _handle_cancel_job = _handle_empty_operation

    def _handle_get_printer_attributes(self, request_id: int, major: int, minor: int) -> None:
        attributes = _build_printer_attributes(self.printer_name, self.host_ip)
        self._send_raw_ipp(build_ipp_response(request_id, IPP_STATUS_OK, attributes, major, minor))

    def _handle_get_job_attributes(self, request_id: int, major: int, minor: int) -> None:
        attributes = (
            bytes([IPP_TAG_JOB])
            + _encode_integer_attribute("job-id", request_id)
            + _encode_enum_attribute("job-state", 9)
            + _encode_text_attribute(IPP_TAG_KEYWORD, "job-state-reasons", "job-completed-successfully")
        )
        self._send_raw_ipp(build_ipp_response(request_id, IPP_STATUS_OK, attributes, major, minor))

    def _send_raw_ipp(self, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/ipp")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_ipp_error(self, request_id: int, status: int) -> None:
        self._send_raw_ipp(build_ipp_response(request_id, status))
