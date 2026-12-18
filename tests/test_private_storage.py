"""Private state cannot inherit a shared parent's access, including for descendants."""

from types import SimpleNamespace

import pytest
import pywintypes
import win32api
import win32con
import win32security

from airprint import storage
from tests.security_fakes import WindowsSecurity
from tests.windows_fakes import WindowsError


@pytest.fixture
def windows_security(monkeypatch, tmp_path):
    security = WindowsSecurity(tmp_path)
    monkeypatch.setattr(pywintypes, "error", WindowsError, raising=False)
    monkeypatch.setattr(storage, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(win32api, "GetCurrentProcess", lambda: -1, raising=False)
    for name, value in {
        "TOKEN_QUERY": 8,
        "OBJECT_INHERIT_ACE": 1,
        "CONTAINER_INHERIT_ACE": 2,
        "GENERIC_ALL": 0x10000000,
    }.items():
        monkeypatch.setattr(win32con, name, value, raising=False)
    for name in (
        "ACL",
        "ACL_REVISION_DS",
        "TokenUser",
        "WinLocalSystemSid",
        "WinBuiltinAdministratorsSid",
        "SE_FILE_OBJECT",
        "DACL_SECURITY_INFORMATION",
        "PROTECTED_DACL_SECURITY_INFORMATION",
        "OpenProcessToken",
        "GetTokenInformation",
        "CreateWellKnownSid",
        "SetNamedSecurityInfo",
    ):
        monkeypatch.setattr(win32security, name, getattr(security, name), raising=False)
    yield security
    assert not security.tokens


def test_private_windows_state_and_descendants_exclude_inherited_public_access(tmp_path, windows_security):
    root = tmp_path / "private-state"
    storage.private_directory(root)
    document = root / "pending-document"
    document.write_bytes(b"private")
    directory = root / "child"
    directory.mkdir()
    outsider = "S-1-5-21-1-2-3-2000"
    for path in (root, document, directory):
        assert not windows_security.allows(path, outsider, 0x120089)
        for principal in (windows_security.owner, windows_security.system, windows_security.administrators):
            assert windows_security.allows(path, principal, 0x120089)
            assert windows_security.allows(path, principal, 0x120116)


def test_private_storage_does_not_hide_token_failures_or_leak_token_handles(tmp_path, windows_security):
    windows_security.deny_token_read = True
    with pytest.raises(pywintypes.error, match="denied"):
        storage.private_directory(tmp_path / "private-state")
