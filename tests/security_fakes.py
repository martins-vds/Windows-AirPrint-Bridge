"""Windows allow-ACE inheritance and process-token lifetimes for isolated ACL tests."""

from pathlib import Path

import pywintypes


class AccessList:
    def __init__(self):
        self.aces = []

    def AddAccessAllowedAceEx(self, revision, flags, mask, principal):
        if revision not in (2, 4):
            raise ValueError("Invalid ACL revision")
        self.aces.append((flags, mask, principal))


class ProcessToken:
    def __init__(self, security):
        self.security = security
        self.closed = False
        security.tokens.add(self)

    def Close(self):
        if self.closed:
            raise ValueError("Token handle already closed")
        self.closed = True
        self.security.tokens.remove(self)


class WindowsSecurity:
    ACL = AccessList
    ACL_REVISION_DS = 4
    TokenUser = 1
    WinLocalSystemSid = 22
    WinBuiltinAdministratorsSid = 26
    SE_FILE_OBJECT = 1
    DACL_SECURITY_INFORMATION = 4
    PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
    owner = "S-1-5-21-1-2-3-1000"
    system = "S-1-5-18"
    administrators = "S-1-5-32-544"
    everyone = "S-1-1-0"

    def __init__(self, parent):
        self.tokens = set()
        self.descriptors = {Path(parent): ([(3, 0x10000000, self.everyone)], False)}
        self.deny_token_read = False

    def OpenProcessToken(self, process, access):
        if process != -1 or access != 8:
            raise ValueError("Invalid process-token request")
        return ProcessToken(self)

    def GetTokenInformation(self, token, information):
        if token.closed:
            raise ValueError("Token handle is closed")
        if self.deny_token_read:
            raise pywintypes.error(5, "GetTokenInformation", "Access is denied.")
        if information != self.TokenUser:
            raise NotImplementedError("Only TokenUser is implemented")
        return self.owner, 0

    def CreateWellKnownSid(self, kind, domain):
        return {22: self.system, 26: self.administrators}[kind]

    def SetNamedSecurityInfo(self, path, kind, flags, owner, group, dacl, sacl):
        if kind != self.SE_FILE_OBJECT:
            raise NotImplementedError("Only file security is implemented")
        if flags & self.DACL_SECURITY_INFORMATION:
            self.descriptors[Path(path)] = (list(dacl.aces), bool(flags & self.PROTECTED_DACL_SECURITY_INFORMATION))

    def allows(self, path, principal, rights):
        path = Path(path)
        inheritance = 2 if path.is_dir() else 1
        for depth, candidate in enumerate((path, *path.parents)):
            descriptor = self.descriptors.get(candidate)
            if descriptor is None:
                continue
            aces, protected = descriptor
            for flags, mask, sid in aces:
                applies = depth == 0 or bool(flags & inheritance)
                granted = bool(mask & 0x10000000) or mask & rights == rights
                if applies and granted and sid in (principal, self.everyone):
                    return True
            if protected:
                return False
        return False
