"""Persistent TLS failures explain the operator action instead of replacing identity."""

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from airprint.tls import server_context
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("setting", ["tls_certificate_file", "tls_private_key_file"])
def test_non_filename_tls_settings_are_rejected_even_when_their_value_is_false(print_device, setting):
    _, _, _, config = print_device
    with pytest.raises(ValueError, match="(?i)filenames"):
        server_context({setting: 0}, "127.0.0.1")
    assert not config.with_name("airprint-tls").exists()


def test_missing_generated_private_key_preserves_the_certificate_and_explains_the_failure(print_device):
    _, _, _, config = print_device
    server_context({}, "127.0.0.1")
    identity = config.with_name("airprint-tls")
    certificate = identity / "certificate.pem"
    contents = certificate.read_bytes()
    key = identity / "private-key.pem"
    key.unlink()
    with pytest.raises(OSError, match="(?i)private key is missing"):
        server_context({}, "127.0.0.1")
    assert certificate.read_bytes() == contents
    assert not key.exists()


def test_a_wrong_generated_key_type_is_not_reported_as_an_unexplained_identity_failure(print_device):
    _, _, _, config = print_device
    server_context({}, "127.0.0.1")
    identity = config.with_name("airprint-tls")
    wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    (identity / "private-key.pem").write_bytes(wrong_key)
    with pytest.raises(ValueError, match="(?i)elliptic-curve private key"):
        server_context({}, "127.0.0.1")
    assert (identity / "private-key.pem").read_bytes() == wrong_key


def test_identity_creation_identifies_the_actual_persistent_certificate_in_its_log(print_device, caplog):
    _, _, _, config = print_device
    server_context({}, "127.0.0.1")
    certificate = config.with_name("airprint-tls") / "certificate.pem"
    assert certificate.is_file()
    assert any(
        record.levelname == "INFO"
        and "generated" in record.getMessage().lower()
        and str(certificate) in record.getMessage()
        for record in caplog.records
    )
