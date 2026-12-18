"""Rejection remains terminal and gives clients and operators an actionable cause."""

import http.client
import socket
import ssl

import pytest

from airprint.tls import server_context
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_ipps_transport import secure_post
from tests.test_printing_behavior import print_device as print_device


def test_missing_operation_group_cannot_be_inferred_from_the_following_attribute_names(
    running_bridge, print_device, pdf_document
):
    _, gdi, _, _ = print_device
    valid = packet(2, document=pdf_document)
    with running_bridge() as address:
        header, _ = response_groups(_post(address, valid[:8] + valid[9:]))
        assert header[2] == 0x0400
        assert not gdi.jobs


def test_a_rejected_http_header_does_not_continue_into_ipp_processing(running_bridge, print_device, caplog):
    _, gdi, _, _ = print_device
    with running_bridge() as address, socket.create_connection(address, timeout=3) as client:
        client.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nX-Long: " + b"x" * 65536 + b"\r\n\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 431
        response.read()
        assert client.recv(1) == b""
        assert not gdi.jobs
        assert not any(record.levelname in ("ERROR", "CRITICAL") for record in caplog.records)


@pytest.mark.parametrize(
    "operation,attributes,status,context",
    [
        (11, (("document-format", "application/postscript", 0x49),), 0x040A, ("document", "format")),
        (2, (("requesting-user-uri", "relative-user", 0x45),), 0x0400, ("requesting-user-uri", "absolute")),
        (2, (("document-password", b"secret", 0x30),), 0x0400, ("document-password", "tls")),
    ],
)
def test_rejected_client_options_keep_the_request_id_and_the_specific_cause(
    running_bridge, print_device, pdf_document, caplog, operation, attributes, status, context
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(
            _post(
                address,
                packet(operation, operation_attributes=attributes, document=pdf_document if operation == 2 else b""),
            )
        )
        assert header[2] == status
        assert not gdi.jobs
        assert any(
            record.levelname == "WARNING"
            and "73" in record.getMessage()
            and all(word in record.getMessage().lower() for word in context)
            for record in caplog.records
        )


@pytest.mark.parametrize(
    "values,explanation",
    [
        ((("document-password", "secret", 0x41),), "type"),
        ((("document-password", b"first", 0x30), ("", b"second", 0x30)), "octetstring"),
    ],
)
def test_secure_document_passwords_still_require_one_octet_string(
    running_bridge, print_device, pdf_document, caplog, values, explanation
):
    _, gdi, _, config = print_device
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    trusted.minimum_version = ssl.TLSVersion.TLSv1_2
    with running_bridge(tls_context=context) as address:
        header, _ = secure_post(
            address,
            trusted,
            packet(2, operation_attributes=values, document=pdf_document),
        )
        assert header[2] == 0x0400
        assert not gdi.jobs
        assert any(
            record.levelname == "WARNING"
            and "73" in record.getMessage()
            and "document-password" in record.getMessage().lower()
            and explanation in record.getMessage().lower()
            for record in caplog.records
        )
