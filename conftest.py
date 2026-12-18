"""Satisfy unused Windows imports without inventing successful OS operations."""

import importlib.util
import sys
from types import ModuleType

if sys.platform != "win32":
    sys.modules["winreg"] = ModuleType("winreg")

_WINDOWS_MODULES = (
    "pywintypes",
    "win32api",
    "win32con",
    "win32gui",
    "win32ui",
    "win32security",
    "win32print",
    "win32serviceutil",
    "win32service",
    "win32event",
    "servicemanager",
)

for _name in _WINDOWS_MODULES:
    if _name not in sys.modules and importlib.util.find_spec(_name) is None:
        sys.modules[_name] = ModuleType(_name)

service_util = sys.modules.get("win32serviceutil")
if service_util is not None and not hasattr(service_util, "ServiceFramework"):

    class ServiceFramework:
        """Import-only stand-in; unit tests do not start a Windows service."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("Windows service operations require a real Windows service host")

    service_util.__dict__["ServiceFramework"] = ServiceFramework
    sys.modules["win32serviceutil"] = service_util
