"""Real TLS clients exercise certificate identity and the bounded shared HTTP listener."""

import hashlib
import http.client
import socket
import ssl
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import pymupdf
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pymupdf.mupdf import PDF_ENCRYPT_AES_256, PDF_PERM_PRINT

from airprint.discovery import MDNSAdvertiser
from airprint.limits import ResourceLimits
from airprint.tls import server_context
from tests.discovery_fakes import Discovery
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize(
    "password,permission,status",
    [
        ("reader-secret", PDF_PERM_PRINT, 0),
        ("wrong-secret", PDF_PERM_PRINT, 0x0418),
        (None, PDF_PERM_PRINT, 0x0418),
        ("reader-secret", 0, 0x0419),
        ("owner-secret", 0, 0),
    ],
)
def test_protected_pdf_printing_distinguishes_password_and_permission_failures(
    running_bridge, print_device, tmp_path, caplog, password, permission, status
):
    _, gdi, _, config = print_device
    with pymupdf.open() as document:
        document.new_page(width=72, height=72).insert_text((10, 20), "Protected page")
        data = document.tobytes(
            encryption=PDF_ENCRYPT_AES_256, owner_pw="owner-secret", user_pw="reader-secret", permissions=permission
        )
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    attributes = () if password is None else (("document-password", password.encode(), 0x30),)
    with running_bridge(tls_context=context) as address:
        header, groups = secure_post(address, trusted, packet(2, operation_attributes=attributes, document=data))
        assert header[2] == status
        assert len(gdi.jobs) == (0 if status else 1)
        if not status:
            assert groups[2]["job-uri"][1][0].startswith("ipps:")
            assert groups[2]["job-printer-uri"][1][0].startswith("ipps:")
        _, history = secure_post(
            address,
            trusted,
            packet(10, operation_attributes=(("which-jobs", "all", 0x44), ("requested-attributes", "all", 0x44))),
        )
        if status:
            expected = "document-password-error" if status == 0x0418 else "document-permission-error"
            assert history[2]["job-state-reasons"] == (0x44, [expected])
    for secret in ("reader-secret", "wrong-secret", "owner-secret"):
        assert secret not in caplog.text
        assert secret.encode() not in (tmp_path / "jobs.sqlite3").read_bytes()
        assert secret not in repr(groups)


@pytest.mark.parametrize("operation", [2, 4, 5])
def test_passwords_are_not_accepted_over_plaintext_or_by_validate_or_create(
    running_bridge, print_device, pdf_document, operation
):
    _, gdi, _, config = print_device
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    request = packet(
        operation,
        operation_attributes=(("document-password", b"secret", 0x30),),
        document=pdf_document if operation == 2 else b"",
    )
    with running_bridge(tls_context=context) as address:
        assert response_groups(_post(address, request))[0][2] == 0x0400
        if operation != 2:
            assert secure_post(address, trusted, request)[0][2] == 0x0400
        assert not gdi.jobs


def secure_post(address, context, data):
    connection = http.client.HTTPSConnection(address[0], address[1], context=context, timeout=3)
    try:
        connection.request("POST", "/ipp/print", data)
        result = connection.getresponse()
        assert result.status == 200
        return response_groups(result.read())
    finally:
        connection.close()


def test_advertised_password_capacity_is_usable_and_oversized_passwords_do_not_print(
    running_bridge, print_device, pdf_document, caplog
):
    _, gdi, _, config = print_device
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    with running_bridge(tls_context=context) as address:
        _, attributes = secure_post(address, trusted, packet(11))
        assert secure_post(("localhost", address[1]), trusted, packet(11))[0][2] == 0
        maximum = attributes[4]["document-password-supported"][1][0]
        for extra in (0, 1):
            caplog.clear()
            header, _ = secure_post(
                address,
                trusted,
                packet(
                    2,
                    operation_attributes=(("document-password", b"x" * (maximum + extra), 0x30),),
                    document=pdf_document,
                ),
            )
            assert header[2] == (0x0400 if extra else 0)
            assert len(gdi.jobs) == 1
            if extra:
                assert any("document-password" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("protocol", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
def test_generated_ipps_identity_persists_and_verified_tls_shares_the_http_listener(
    running_bridge, print_device, protocol
):
    _, _, _, config = print_device
    identity = config.with_name("airprint-tls")
    context = server_context({}, "127.0.0.1")
    certificate = identity / "certificate.pem"
    key = identity / "private-key.pem"
    fingerprint = hashlib.sha256(key.read_bytes()).digest()
    trusted = ssl.create_default_context(cafile=str(certificate))
    trusted.minimum_version = protocol
    trusted.maximum_version = protocol
    with running_bridge(tls_context=context) as address:
        _, attributes = secure_post(address, trusted, packet(11))
        uris = attributes[4]["printer-uri-supported"][1]
        security_tag, security = attributes[4]["uri-security-supported"]
        authentication_tag, authentication = attributes[4]["uri-authentication-supported"]
        assert security_tag == authentication_tag == 0x44
        assert [(urlsplit(uri).scheme, mode) for uri, mode in zip(uris, security, strict=True)] == [
            ("ipp", "none"),
            ("ipps", "tls"),
        ]
        assert authentication == ["none", "none"]
        uri = next(value for value in attributes[4]["printer-uri-supported"][1] if value.startswith("ipps:"))
        created, job = secure_post(address, trusted, packet(5, printer_uri=uri))
        assert created[2] == 0
        job_uri = job[2]["job-uri"][1][0]
        assert job_uri.startswith("ipps:")
        listed, history = secure_post(
            address,
            trusted,
            packet(10, operation_attributes=(("which-jobs", "all", 0x44), ("requested-attributes", "all", 0x44))),
        )
        assert listed[2] == 0
        assert history[2]["job-uri"] == (0x45, [job_uri])
        assert history[2]["job-printer-uri"] == (0x45, [uri])
        queried, same_job = secure_post(
            address,
            trusted,
            packet(9, printer_uri=None, operation_attributes=(("job-uri", job_uri, 0x45),)),
        )
        assert queried[2] == 0
        assert same_job[2]["job-uri"] == (0x45, [job_uri])
        assert same_job[2]["job-printer-uri"] == (0x45, [uri])
        closed, _ = secure_post(
            address,
            trusted,
            packet(0x3B, printer_uri=None, operation_attributes=(("job-uri", history[2]["job-uri"][1][0], 0x45),)),
        )
        assert closed[2] == 0
        assert response_groups(_post(address, packet(11)))[0][2] == 0
    restored = server_context({}, "127.0.0.1")
    assert hashlib.sha256(key.read_bytes()).digest() == fingerprint
    with running_bridge(tls_context=restored) as address:
        assert secure_post(address, trusted, packet(11))[0][2] == 0
        with pytest.raises(ssl.SSLCertVerificationError):
            secure_post(address, ssl.create_default_context(), packet(11))


def test_generated_identity_is_usable_with_a_long_dns_hostname_and_non_utc_local_time(
    running_bridge, print_device, monkeypatch
):
    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime.now(timezone.utc)
            if tz is None:
                return instant.astimezone(timezone(timedelta(hours=11))).replace(tzinfo=None)
            return instant.astimezone(tz)

    _, _, _, config = print_device
    monkeypatch.setattr("airprint.tls.datetime", LocalClock)
    monkeypatch.setattr(socket, "gethostname", lambda: "print-room." + "a" * 55 + ".example.test")
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    with running_bridge(tls_context=context) as address:
        assert secure_post(address, trusted, packet(11))[0][2] == 0
        assert secure_post(("localhost", address[1]), trusted, packet(11))[0][2] == 0


def test_operator_certificates_are_loaded_instead_of_replaced_by_a_generated_identity(running_bridge, print_device):
    _, _, _, config = print_device
    server_context({}, "127.0.0.1")
    identity = config.with_name("airprint-tls")
    certificate, key = identity / "certificate.pem", identity / "private-key.pem"
    fingerprint = hashlib.sha256(certificate.read_bytes()).digest()
    configured = {"tls_certificate_file": str(certificate), "tls_private_key_file": str(key)}
    with running_bridge(tls_context=server_context(configured, "192.0.2.10")) as address:
        assert secure_post(address, ssl.create_default_context(cafile=str(certificate)), packet(11))[0][2] == 0
    assert hashlib.sha256(certificate.read_bytes()).digest() == fingerprint
    with pytest.raises(ValueError, match="both"):
        server_context({"tls_certificate_file": str(certificate)}, "127.0.0.1")


def test_an_unfinished_tls_handshake_is_bounded_and_interrupted_by_server_shutdown(running_bridge):
    context = server_context({}, "127.0.0.1")
    with socket.socket() as stalled:
        stalled.settimeout(3)
        with running_bridge(tls_context=context, limits=ResourceLimits(max_request_workers=1)) as address:
            stalled.connect(address)
            stalled.sendall(b"\x16")
            connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
            try:
                connection.request("POST", "/ipp/print", packet(11))
                response = connection.getresponse()
                assert response.status == 503
                response.read()
            finally:
                connection.close()
        with suppress(ConnectionResetError):
            assert stalled.recv(1) == b""


def test_http_upgrade_switches_to_verified_tls_before_answering_options_and_ipp(running_bridge, print_device):
    _, _, _, config = print_device
    context = server_context({}, "127.0.0.1")
    certificate = config.with_name("airprint-tls") / "certificate.pem"
    trusted = ssl.create_default_context(cafile=str(certificate))
    trusted.minimum_version = ssl.TLSVersion.TLSv1_2
    with running_bridge(tls_context=context) as address, socket.create_connection(address, timeout=3) as raw:
        raw.sendall(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: TLS/1.0\r\n\r\n")
        with raw.makefile("rb") as response:
            assert response.readline().startswith(b"HTTP/1.1 101 ")
            while True:
                line = response.readline()
                assert line, "The server closed before completing the upgrade response"
                if line == b"\r\n":
                    break
        with trusted.wrap_socket(raw, server_hostname="127.0.0.1") as secure:
            options = http.client.HTTPResponse(secure)
            options.begin()
            assert options.status == 200 and options.read() == b""
            data = packet(11)
            secure.sendall(
                b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/ipp\r\n"
                + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                + data
            )
            result = http.client.HTTPResponse(secure)
            result.begin()
            assert result.status == 200 and response_groups(result.read())[0][2] == 0


@pytest.mark.parametrize("finalize", ["send-final-document", "close-job"])
def test_staged_pdf_passwords_remain_memory_only_until_secure_job_completion(
    running_bridge, print_device, tmp_path, caplog, finalize
):
    _, gdi, _, config = print_device
    with pymupdf.open() as document:
        document.new_page(width=72, height=72).insert_text((10, 20), "Staged secret")
        data = document.tobytes(
            encryption=PDF_ENCRYPT_AES_256,
            owner_pw="staged-owner-password",
            user_pw="staged-reader-password",
            permissions=PDF_PERM_PRINT,
        )
    context = server_context({}, "127.0.0.1")
    certificate = config.with_name("airprint-tls") / "certificate.pem"
    trusted = ssl.create_default_context(cafile=str(certificate))
    with running_bridge(tls_context=context) as address:
        created, response = secure_post(address, trusted, packet(5))
        assert created[2] == 0
        identifier = response[2]["job-id"][1][0]
        job_uri = response[2]["job-uri"][1][0]
        target = urlsplit(job_uri)
        assert (target.scheme, target.hostname, target.port) == ("ipps", address[0], address[1])
        sent, response = secure_post(
            address,
            trusted,
            packet(
                6,
                operation_attributes=(
                    ("job-id", identifier, 0x21),
                    ("last-document", False, 0x22),
                    ("document-password", b"staged-reader-password", 0x30),
                ),
                document=data,
            ),
        )
        assert sent[2] == 0 and not gdi.jobs
        assert response[2]["job-uri"] == (0x45, [job_uri])
        assert b"staged-reader-password" not in (tmp_path / "jobs.sqlite3").read_bytes()
        if finalize == "close-job":
            request = packet(0x3B, operation_attributes=(("job-id", identifier, 0x21),))
        else:
            request = packet(6, operation_attributes=(("job-id", identifier, 0x21), ("last-document", True, 0x22)))
        completed, response = secure_post(address, trusted, request)
        assert completed[2] == 0 and len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1
        assert response[2]["job-uri"] == (0x45, [job_uri])
        assert "staged-reader-password" not in repr(response)
        assert not list((tmp_path / "jobs.sqlite3.pending").iterdir())
    assert "staged-reader-password" not in caplog.text
    assert b"staged-reader-password" not in (tmp_path / "jobs.sqlite3").read_bytes()


@pytest.mark.parametrize("password,status", [(None, 0x0419), (b"owner-secret", 0), (b"\xff", 0x0418)])
def test_empty_user_password_does_not_bypass_print_restrictions(running_bridge, print_device, password, status):
    _, gdi, _, config = print_device
    with pymupdf.open() as document:
        document.new_page(width=72, height=72)
        data = document.tobytes(encryption=PDF_ENCRYPT_AES_256, owner_pw="owner-secret", user_pw="", permissions=0)
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    attributes = () if password is None else (("document-password", password, 0x30),)
    with running_bridge(tls_context=context) as address:
        header, _ = secure_post(address, trusted, packet(2, operation_attributes=attributes, document=data))
        assert header[2] == status and len(gdi.jobs) == (0 if status else 1)


@pytest.mark.parametrize("values", [(b"a", b"b"), (b"x" * 1024,)])
def test_document_passwords_require_one_bounded_octet_string(running_bridge, print_device, pdf_document, values):
    _, gdi, _, config = print_device
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    attributes = tuple(("document-password" if index == 0 else "", value, 0x30) for index, value in enumerate(values))
    with running_bridge(tls_context=context) as address:
        header, _ = secure_post(address, trusted, packet(2, operation_attributes=attributes, document=pdf_document))
        assert header[2] == 0x0400 and not gdi.jobs


@pytest.mark.parametrize(
    "hostname,expected_target",
    [
        ("workstation", "workstation.local"),
        ("workstation.lab", "workstation-lab.local"),
        ("a" * 61, "a" * 60 + ".local"),
    ],
)
def test_tls_certificate_matches_the_dns_sd_target_and_ignores_a_repeated_upgrade(
    running_bridge, print_device, monkeypatch, hostname, expected_target
):
    monkeypatch.setattr(socket, "gethostname", lambda: hostname)
    _, _, _, config = print_device
    discovery = Discovery()
    advertiser = MDNSAdvertiser("Canon", "127.0.0.1", secure=True, zeroconf_factory=discovery)
    advertiser.register()
    try:
        target = discovery.services[0].server.rstrip(".")
        assert target == expected_target
    finally:
        advertiser.unregister()
    context = server_context({}, "127.0.0.1")
    trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
    trusted.minimum_version = ssl.TLSVersion.TLSv1_2
    with running_bridge(tls_context=context) as address, socket.create_connection(address, timeout=3) as raw:
        with trusted.wrap_socket(raw, server_hostname=target) as secure:
            secure.sendall(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\nUpgrade: TLS/1.0\r\n\r\n")
            response = http.client.HTTPResponse(secure)
            response.begin()
            assert response.status == 200 and response.read() == b""


@pytest.mark.parametrize("problem", ["near-expiry", "not-yet-valid", "changed-name"])
def test_generated_certificates_are_renewed_without_replacing_the_private_key(running_bridge, print_device, problem):
    _, _, _, config = print_device
    server_context({}, "127.0.0.1")
    directory = config.with_name("airprint-tls")
    certificate = directory / "certificate.pem"
    key_path = directory / "private-key.pem"
    original_key = key_path.read_bytes()
    key = serialization.load_pem_private_key(original_key, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise TypeError("The test identity requires its generated EC private key")
    now = datetime.now(timezone.utc)
    before = now + timedelta(hours=1) if problem == "not-yet-valid" else now - timedelta(days=1)
    after = now + timedelta(days=10) if problem == "near-expiry" else now + timedelta(days=365)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "old-printer")])
    names = (
        x509.SubjectAlternativeName([x509.DNSName("old-printer.invalid")])
        if problem == "changed-name"
        else x509.load_pem_x509_certificate(certificate.read_bytes())
        .extensions.get_extension_for_class(x509.SubjectAlternativeName)
        .value
    )
    outdated = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(before)
        .not_valid_after(after)
        .add_extension(names, critical=False)
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    certificate.write_bytes(outdated)
    context = server_context({}, "127.0.0.1")
    assert key_path.read_bytes() == original_key and certificate.read_bytes() != outdated
    trusted = ssl.create_default_context(cafile=str(certificate))
    with running_bridge(tls_context=context) as address:
        assert secure_post(address, trusted, packet(11))[0][2] == 0


def test_nonfilename_tls_configuration_fails_before_creating_an_identity(print_device):
    _, _, _, config = print_device
    with pytest.raises(ValueError, match="filenames"):
        server_context({"tls_certificate_file": None, "tls_private_key_file": None}, "127.0.0.1")
    assert not config.with_name("airprint-tls").exists()
