"""Isolated Windows printer state; no host print queues are modified."""

import socket
import winreg

import ifaddr
import pytest
import pywintypes
import win32con
import win32gui
import win32print
import win32ui
import zeroconf

from airprint import settings
from tests.discovery_fakes import Discovery
from tests.gdi_fakes import GDI
from tests.network_fakes import OfflineSocket
from tests.windows_fakes import CONSTANTS, DevMode, Registry, Spooler, WindowsError


@pytest.fixture(autouse=True)
def offline_network(monkeypatch):
    discovery = Discovery()
    monkeypatch.setattr(socket, "socket", OfflineSocket)
    monkeypatch.setattr(zeroconf, "Zeroconf", discovery)
    monkeypatch.setattr(
        ifaddr,
        "get_adapters",
        lambda: [
            ifaddr.Adapter("lan", "Offline LAN", [ifaddr.IP("192.0.2.10", 24, "Offline LAN")], 2),
            ifaddr.Adapter("loopback", "Loopback", [ifaddr.IP("127.0.0.1", 8, "Loopback")], 1),
        ],
    )
    yield
    assert not discovery.services


@pytest.fixture
def printer_system(monkeypatch, tmp_path):
    spooler = Spooler()
    geometry = GDI(spooler)
    for module, replacement in ((win32gui, geometry.gui), (win32ui, geometry.ui)):
        for name, value in vars(replacement).items():
            monkeypatch.setattr(module, name, value, raising=False)
    registry = Registry()
    for name in (
        "PRINTER_ENUM_LOCAL",
        "PRINTER_ENUM_CONNECTIONS",
        "EnumPrinters",
        "GetDefaultPrinterW",
        "GetDefaultPrinter",
        "OpenPrinter",
        "ClosePrinter",
        "DocumentProperties",
        "GetPrinter",
        "DeviceCapabilities",
        "GetJob",
        "SetJob",
    ):
        monkeypatch.setattr(win32print, name, getattr(spooler, name), raising=False)
    for name, value in vars(CONSTANTS).items():
        monkeypatch.setattr(win32con, name, value, raising=False)
    monkeypatch.setattr(pywintypes, "DEVMODEType", DevMode, raising=False)
    monkeypatch.setattr(pywintypes, "error", WindowsError, raising=False)
    for name in ("HKEY_USERS", "KEY_READ", "EnumKey", "OpenKey", "QueryValueEx"):
        monkeypatch.setattr(winreg, name, getattr(registry, name), raising=False)
    config = tmp_path / "config.json"
    config.write_text("{}")
    monkeypatch.setattr(settings, "CONFIG_FILE", config)
    try:
        yield spooler, registry, config
        assert spooler.handles == {}
        assert registry.open_keys == set()
    finally:
        geometry.close()
