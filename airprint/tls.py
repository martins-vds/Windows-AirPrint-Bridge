"""Persistent IPPS identity, with private generated keys and explicit operator overrides."""

from __future__ import annotations

import ipaddress
import os
import socket
import ssl
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from . import settings
from .network import mdns_hostname
from .settings import logger
from .storage import private_directory


def _write_identity(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        with temporary.open("wb") as stream:
            temporary.chmod(0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _private_key(path: Path) -> ec.EllipticCurvePrivateKey:
    if path.exists():
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError("The generated TLS key is not an elliptic-curve private key")
        return key
    key = ec.generate_private_key(ec.SECP256R1())
    _write_identity(
        path,
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
    )
    return key


def _identity_names(hostname: str, host_ip: str, addresses: tuple[str, ...] = ()) -> list[x509.GeneralName]:
    return [
        *(
            x509.DNSName(name.encode("idna").decode("ascii"))
            for name in (hostname, mdns_hostname(hostname), "localhost")
        ),
        *(
            x509.IPAddress(ipaddress.ip_address(address))
            for address in dict.fromkeys(value.partition("%")[0] for value in (host_ip, *addresses, "127.0.0.1", "::1"))
        ),
    ]


def _certificate(
    key: ec.EllipticCurvePrivateKey, hostname: str, host_ip: str, addresses: tuple[str, ...] = ()
) -> bytes:
    now = datetime.now(timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname[:64])])
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(_identity_names(hostname, host_ip, addresses)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )


def _generated_identity(host_ip: str, addresses: tuple[str, ...] = ()) -> tuple[Path, Path]:
    directory = settings.CONFIG_FILE.with_name("airprint-tls")
    private_directory(directory)
    certificate, private_key = directory / "certificate.pem", directory / "private-key.pem"
    if certificate.exists() and not private_key.exists():
        raise OSError("The generated TLS certificate exists but its private key is missing")
    key = _private_key(private_key)
    hostname = socket.gethostname()
    if not _current_certificate(certificate, hostname, host_ip, addresses):
        _write_identity(certificate, _certificate(key, hostname, host_ip, addresses))
        logger.info("Generated a persistent self-signed IPPS certificate at %s", certificate)
    return certificate, private_key


def _current_certificate(path: Path, hostname: str, host_ip: str, addresses: tuple[str, ...] = ()) -> bool:
    if not path.exists():
        return False
    certificate = x509.load_pem_x509_certificate(path.read_bytes())
    names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    now = datetime.now(timezone.utc)
    current_period = certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc - timedelta(days=30)
    return current_period and all(name in names for name in _identity_names(hostname, host_ip, addresses))


def server_context(config: Mapping[str, object], host_ip: str, *, addresses: tuple[str, ...] = ()) -> ssl.SSLContext:
    certificate = config.get("tls_certificate_file", "")
    private_key = config.get("tls_private_key_file", "")
    if not isinstance(certificate, str) or not isinstance(private_key, str):
        raise ValueError("TLS certificate and private-key settings must be filenames")
    if bool(certificate) != bool(private_key):
        raise ValueError("Configure both tls_certificate_file and tls_private_key_file")
    paths = (Path(certificate), Path(private_key)) if certificate else _generated_identity(host_ip, addresses)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(*paths, password="")
    return context
