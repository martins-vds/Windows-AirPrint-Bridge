"""Malformed and upgrading clients cannot leak output or strand the listener."""

import http.client
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from airprint.limits import ResourceLimits
from airprint.tls import server_context
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device
from tests.test_resource_lifetimes import resource_servers as resource_servers


def test_comma_separated_upgrade_options_negotiate_the_announced_protocols(running_bridge, print_device):
    _, _, _, config = print_device
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    trusted.minimum_version = ssl.TLSVersion.TLSv1_2
    with running_bridge(tls_context=context) as address, socket.create_connection(address, timeout=3) as raw:
        raw.sendall(
            b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\n"
            b"Connection: keep-alive, uPgRaDe\r\nUpgrade: TLS/1.0, HTTP/1.1\r\n\r\n"
        )
        with raw.makefile("rb") as stream:
            assert stream.readline().startswith(b"HTTP/1.1 101 ")
            headers = http.client.parse_headers(stream)
            assert headers["Connection"].lower() == "upgrade"
            assert [value.strip() for value in headers["Upgrade"].split(",")] == ["TLS/1.0", "HTTP/1.1"]
        with trusted.wrap_socket(raw, server_hostname="127.0.0.1") as secure:
            options = http.client.HTTPResponse(secure)
            options.begin()
            assert options.status == 200 and options.read() == b""
            data = packet(11)
            secure.sendall(
                b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\n"
                + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                + data
            )
            result = http.client.HTTPResponse(secure)
            result.begin()
            assert result.status == 200 and response_groups(result.read())[0][2] == 0


@pytest.mark.parametrize(
    "headers",
    [
        b"Connection: Upgrade\r\n",
        b"Upgrade: TLS/1.0\r\n",
        b"Connection: Upgrade\r\nUpgrade: HTTP/1.1\r\n",
    ],
)
def test_partial_or_unrelated_upgrade_headers_remain_ordinary_http(running_bridge, headers):
    context = server_context({}, "127.0.0.1")
    with running_bridge(tls_context=context) as address, socket.create_connection(address, timeout=3) as client:
        client.sendall(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\n" + headers + b"\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200 and response.read() == b""


def test_an_unavailable_tls_upgrade_reports_the_cause_and_does_not_dispatch_the_request(running_bridge):
    with running_bridge() as address, socket.create_connection(address, timeout=3) as client:
        client.sendall(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: TLS/1.0\r\n\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 501
        assert "tls" in response.reason.lower() and "unavailable" in response.reason.lower()
        assert b"unavailable" in response.read().lower()
        assert client.recv(1) == b""
        assert response_groups(_post(address, packet(11)))[0][2] == 0


def test_shutdown_interrupts_an_upgraded_client_that_never_starts_its_tls_handshake(resource_servers):
    server = resource_servers(
        tls_context=server_context({}, "127.0.0.1"),
        limits=ResourceLimits(max_request_workers=1, socket_timeout_seconds=30),
    )

    def stop():
        server.shutdown()
        server.server_close()

    with ThreadPoolExecutor(max_workers=1) as closer:
        with socket.create_connection(server.server_address, timeout=3) as client:
            client.sendall(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: TLS/1.0\r\n\r\n")
            with client.makefile("rb") as stream:
                assert stream.readline().startswith(b"HTTP/1.1 101 ")
                http.client.parse_headers(stream)
            closer.submit(stop).result(timeout=3)


@pytest.mark.parametrize("version,host", [("1.1", "localhost:"), ("1.1", "localhost:0"), ("1.0", "localhost:")])
def test_invalid_hosts_cannot_print_and_the_rejection_identifies_the_client(
    running_bridge, print_device, pdf_document, caplog, version, host
):
    _, gdi, _, _ = print_device
    data = packet(2, document=pdf_document)
    with running_bridge() as address, socket.create_connection(address, timeout=3) as client:
        peer = client.getsockname()
        client.sendall(
            f"POST /ipp/print HTTP/{version}\r\nHost: {host}\r\nContent-Length: {len(data)}\r\n\r\n".encode("ascii")
            + data
        )
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 400
        assert "host" in response.reason.lower()
        response.read()
        assert client.recv(1) == b""
        assert not gdi.jobs
        assert any(
            record.levelname == "WARNING"
            and "host" in record.getMessage().lower()
            and peer[0] in record.getMessage()
            and str(peer[1]) in record.getMessage()
            for record in caplog.records
        )


@pytest.mark.parametrize("framing", ["length", "chunk", "chunk-line"])
def test_oversized_framing_is_rejected_without_waiting_for_a_body_and_preserves_its_diagnostic(
    running_bridge, print_device, caplog, framing
):
    _, gdi, _, _ = print_device
    with running_bridge(limits=ResourceLimits(max_request_bytes=1024)) as address:
        with socket.create_connection(address, timeout=3) as client:
            peer = client.getsockname()
            if framing == "length":
                headers, body = b"Content-Length: 1025\r\n", b""
            else:
                headers = b"Transfer-Encoding: chunked\r\n"
                body = b"401\r\n" if framing == "chunk" else b"1;" + b"x" * 65535 + b"\r\n"
            client.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\n" + headers + b"\r\n" + body)
            response = http.client.HTTPResponse(client)
            response.begin()
            assert response.status == 413
            cause = "HTTP chunk line" if framing == "chunk-line" else "HTTP request body"
            assert cause.lower() in response.reason.lower()
            response.read()
            assert not gdi.jobs
            assert any(
                record.levelname == "WARNING"
                and cause.lower() in record.getMessage().lower()
                and peer[0] in record.getMessage()
                and str(peer[1]) in record.getMessage()
                for record in caplog.records
            )
        assert response_groups(_post(address, packet(11)))[0][2] == 0


@pytest.mark.parametrize(
    "name,tag,size,expected", [("printer-resolution", 0x32, 8, "9"), ("page-ranges", 0x33, 7, "8")]
)
def test_malformed_typed_values_report_the_required_length_without_producing_output(
    running_bridge, print_device, pdf_document, caplog, name, tag, size, expected
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(
            _post(address, packet(2, job_attributes=((name, b"\x00" * size, tag),), document=pdf_document))
        )
        assert header[2] == 0x0400
        assert not gdi.jobs
        assert any(
            record.levelname == "WARNING" and f"{expected} bytes" in record.getMessage() and "73" in record.getMessage()
            for record in caplog.records
        )


def test_a_failed_tls_handshake_logs_the_peer_and_releases_capacity(running_bridge, caplog):
    context = server_context({}, "127.0.0.1")
    with running_bridge(tls_context=context, limits=ResourceLimits(max_request_workers=1)) as address:
        with socket.create_connection(address, timeout=3) as client:
            peer = client.getsockname()
            client.sendall(b"\x16\x03\x03\x00\x04\xff\x00\x00\x00")
            while client.recv(4096):
                pass
        deadline = time.monotonic() + 3
        while True:
            connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
            try:
                connection.request("POST", "/ipp/print", packet(11))
                response = connection.getresponse()
                data = response.read()
            finally:
                connection.close()
            if response.status != 503:
                assert response.status == 200 and response_groups(data)[0][2] == 0
                break
            assert time.monotonic() < deadline, "The failed TLS client retained the only worker"
        assert any(
            record.levelname == "ERROR"
            and peer[0] in record.getMessage()
            and str(peer[1]) in record.getMessage()
            and record.exc_info
            and isinstance(record.exc_info[1], ssl.SSLError)
            for record in caplog.records
        )
