"""Private directories shared by confidential document staging and TLS identities."""

from __future__ import annotations

import sys
from pathlib import Path


def private_directory(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise OSError("The private state directory must not be a link")
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    if sys.platform != "win32":
        path.chmod(0o700)
        return
    _windows_directory_permissions(path)


def _windows_directory_permissions(path: Path) -> None:
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        owner = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()
    acl = win32security.ACL()
    principals = (
        owner,
        win32security.CreateWellKnownSid(win32security.WinLocalSystemSid, None),
        win32security.CreateWellKnownSid(win32security.WinBuiltinAdministratorsSid, None),
    )
    for principal in principals:
        acl.AddAccessAllowedAceEx(
            win32security.ACL_REVISION_DS,
            win32con.OBJECT_INHERIT_ACE | win32con.CONTAINER_INHERIT_ACE,
            win32con.GENERIC_ALL,
            principal,
        )
    win32security.SetNamedSecurityInfo(
        str(path),
        win32security.SE_FILE_OBJECT,
        win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
        None,
        None,
        acl,
        None,
    )
