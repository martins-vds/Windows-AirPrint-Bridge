"""Use real IPv6 sockets for IPP, IPPS, returned job URIs, and administration."""

import http.client
import socket
import ssl
import threading
from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest

from airprint import settings
from airprint.http import IPPRequestHandler
from airprint.server import ThreadedIPPServer
from airprint.tls import server_context
from tests.ipp_wire import response_groups
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_printing_behavior import print_device as print_device


@contextmanager
def ipv6_listener(tls, worker_slots=None):
    class Handler(IPPRequestHandler):
        printer_name = "Canon"
        host_ip = "::1"

    server = ThreadedIPPServer(("::1", 0), Handler, tls_context=tls, worker_slots=worker_slots)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


@pytest.mark.parametrize("secure", [False, True])
def test_an_ipv6_client_can_discover_capabilities_print_and_poll_the_returned_job_uri(
    print_device, pdf_document, secure
):
    _, device, _, _ = print_device
    tls = server_context({}, "::1") if secure else None
    context = (
        ssl.create_default_context(cafile=str(settings.CONFIG_FILE.with_name("airprint-tls") / "certificate.pem"))
        if secure
        else None
    )
    with ipv6_listener(tls) as port:
        connection = (
            http.client.HTTPSConnection("::1", port, context=context, timeout=5)
            if secure
            else http.client.HTTPConnection("::1", port, timeout=5)
        )
        try:
            uri = f"{'ipps' if secure else 'ipp'}://[::1]:{port}/ipp/print"
            connection.request("POST", "/ipp/print", body=packet(11, printer_uri=uri))
            response = connection.getresponse()
            header, description = response_groups(response.read())
            assert response.status == 200 and header[2] == 0
            assert uri in description[4]["printer-uri-supported"][1]
            connection.request("POST", "/ipp/print", body=packet(2, printer_uri=uri, document=pdf_document))
            response = connection.getresponse()
            header, created = response_groups(response.read())
            assert response.status == 200 and header[2] == 0
            job_uri = created[2]["job-uri"][1][0]
            parsed = urlsplit(job_uri)
            assert parsed.hostname == "::1" and parsed.port == port
            assert len(device.jobs) == 1
            connection.request(
                "POST",
                "/ipp/print",
                body=packet(9, printer_uri=None, operation_attributes=(("job-uri", job_uri, 0x45),)),
            )
            header, polled = response_groups(connection.getresponse().read())
            assert header[2] == 0
            assert polled[2]["job-id"] == created[2]["job-id"]
        finally:
            connection.close()


@pytest.mark.parametrize("name", ["2001:db8::10", "fe80::10"])
def test_generated_tls_identity_authenticates_every_advertised_address_and_ignores_local_zone_numbers(
    print_device, name
):
    _, _, _, config = print_device
    names = ("2001:db8::10", "fe80::10%12")
    tls = server_context({}, "192.0.2.10", addresses=names)
    certificate = config.with_name("airprint-tls") / "certificate.pem"
    original = certificate.read_bytes()
    server_context({}, "192.0.2.10", addresses=("2001:db8::10", "fe80::10%15"))
    assert certificate.read_bytes() == original
    trusted = ssl.create_default_context(cafile=str(certificate))
    trusted.minimum_version = ssl.TLSVersion.TLSv1_2
    with ipv6_listener(tls) as port, socket.create_connection(("::1", port), timeout=5) as raw:
        with trusted.wrap_socket(raw, server_hostname=name) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            assert connection.recv(4096).startswith(b"HTTP/1.1 200")


def test_separate_listeners_share_one_global_worker_budget(print_device):
    workers = threading.BoundedSemaphore(1)
    with ipv6_listener(None, workers) as first_port, ipv6_listener(None, workers) as second_port:
        with socket.create_connection(("::1", first_port), timeout=5) as first:
            first.sendall(
                b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\nExpect: 100-continue\r\n\r\n"
            )
            assert first.recv(4096).startswith(b"HTTP/1.1 100 Continue")
            second = http.client.HTTPConnection("::1", second_port, timeout=5)
            try:
                second.request("OPTIONS", "/")
                response = second.getresponse()
                assert response.status == 503
                response.read()
            finally:
                second.close()
                first.shutdown(socket.SHUT_RDWR)
