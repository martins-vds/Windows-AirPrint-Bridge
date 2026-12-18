"""Stateful substitutes for the documented Win32 printer and registry contracts."""

import copy
import ctypes
import operator
import time
from datetime import datetime, timezone
from types import SimpleNamespace

CONSTANTS = SimpleNamespace(
    DM_OUT_BUFFER=2,
    DM_IN_BUFFER=8,
    DM_ORIENTATION=1,
    DM_PAPERSIZE=2,
    DM_PAPERLENGTH=4,
    DM_PAPERWIDTH=8,
    DM_COPIES=0x100,
    DM_COLOR=0x800,
    DM_DUPLEX=0x1000,
    DM_PRINTQUALITY=0x400,
    DM_YRESOLUTION=0x2000,
    DM_DEFAULTSOURCE=0x200,
    DM_MEDIATYPE=0x2000000,
    DMDUP_SIMPLEX=1,
    DMCOLOR_MONOCHROME=1,
    DMCOLOR_COLOR=2,
    DMORIENT_PORTRAIT=1,
    DMORIENT_LANDSCAPE=2,
    DMPAPER_LETTER=1,
    DMPAPER_LEGAL=5,
    DMPAPER_A3=8,
    DMPAPER_A4=9,
    DMPAPER_A5=11,
    DMPAPER_A6=70,
    DMPAPER_USER=256,
    DC_PAPERS=2,
    DC_PAPERSIZE=3,
    DC_PAPERNAMES=16,
    DC_COLORDEVICE=32,
    DC_ENUMRESOLUTIONS=13,
    DC_BINS=6,
    DC_MEDIATYPES=35,
    DC_PRINTRATEPPM=31,
    LOGPIXELSX=88,
    LOGPIXELSY=90,
    HORZRES=8,
    VERTRES=10,
)


class DevMode:
    _integer_fields = {
        **dict.fromkeys(
            (
                "Color",
                "Orientation",
                "Copies",
                "PaperSize",
                "PaperWidth",
                "PaperLength",
                "Duplex",
                "PrintQuality",
                "YResolution",
                "DefaultSource",
            ),
            ctypes.c_int16,
        ),
        "Fields": ctypes.c_uint32,
        "MediaType": ctypes.c_uint32,
    }

    def __setattr__(self, name, value):
        converter = self._integer_fields.get(name)
        if converter is not None:
            value = converter(operator.index(value)).value
        super().__setattr__(name, value)

    def __init__(self, extra=0):
        self.Size = 220
        self.DriverExtra = extra
        self.driver_data = bytes(extra)
        self.Fields = 0
        self.Color = 0
        self.Orientation = 0
        self.Copies = 0
        self.PaperSize = 0
        self.PaperWidth = 0
        self.PaperLength = 0
        self.Duplex = 1
        self.PrintQuality = 72
        self.YResolution = 72
        self.DefaultSource = 7
        self.MediaType = 1


def driver_mode():
    mode = DevMode(4)
    mode.Fields = 0x90F
    mode.Color = 2
    mode.Orientation = 1
    mode.Copies = 1
    mode.PaperSize = 9
    mode.PaperWidth = 2100
    mode.PaperLength = 2970
    return mode


class WindowsError(Exception):
    def __init__(self, winerror, funcname, strerror):
        super().__init__(winerror, funcname, strerror)
        self.winerror = winerror
        self.funcname = funcname
        self.strerror = strerror


class Spooler:
    PRINTER_ENUM_LOCAL = 2
    PRINTER_ENUM_CONNECTIONS = 4

    def __init__(self, names=("Canon",)):
        self.printers = {name: driver_mode() for name in names}
        self.connections: set[str] = set()
        self.default_w = None
        self.default_a = None
        self.handles = {}
        self.next_handle = 1
        self.failures = {}
        self.color = 1
        self.output_result = 1
        self.size_result = 224
        self.merge_result = 1
        self.adjusted_paper = None
        self.merged = []
        self.forms = [(9, {"x": 2100, "y": 2970}, "A4")]
        self.resolutions = ((72, 72), (144, 144))
        self.bins = (7, 4)
        self.media_types = (1, 2, 3)
        self.print_rates = {1: 10, 2: 5}
        self.jobs = {}
        self.next_job = 201
        self.status = 0
        self.delayed_delete = False
        self.completions = {}

    def _fail(self, operation):
        if operation in self.failures:
            raise self.failures[operation]

    def EnumPrinters(self, flags):
        self._fail("EnumPrinters")
        return [
            (0, "", name, "")
            for name in self.printers
            if flags & (self.PRINTER_ENUM_CONNECTIONS if name in self.connections else self.PRINTER_ENUM_LOCAL)
        ]

    def GetDefaultPrinterW(self):
        self._fail("GetDefaultPrinterW")
        return self.default_w

    def GetDefaultPrinter(self):
        self._fail("GetDefaultPrinter")
        return self.default_a

    def OpenPrinter(self, name):
        self._fail("OpenPrinter")
        if name not in self.printers:
            raise OSError("Unknown printer")
        handle = self.next_handle
        self.next_handle += 1
        self.handles[handle] = name
        return handle

    def ClosePrinter(self, handle):
        del self.handles[handle]

    def DocumentProperties(self, hwnd, handle, name, output, input_, flags):
        self._fail("DocumentProperties")
        assert hwnd == 0
        assert self.handles[handle] == name
        if flags == 0:
            assert output is None and input_ is None
            return self.size_result
        assert output.DriverExtra >= 4
        if flags == 2:
            self._fail("initialize_devmode")
            assert input_ is None
            if self.output_result >= 0:
                output.__dict__.update(copy.deepcopy(self.printers[name].__dict__))
            return self.output_result
        assert flags == 10 and input_ is output
        self._fail("merge_devmode")
        if self.merge_result < 0:
            return self.merge_result
        for field, flag in {
            "Orientation": 1,
            "PaperSize": 2,
            "PaperLength": 4,
            "PaperWidth": 8,
            "Copies": 0x100,
            "Color": 0x800,
            "Duplex": 0x1000,
            "PrintQuality": 0x400,
            "YResolution": 0x2000,
            "DefaultSource": 0x200,
            "MediaType": 0x2000000,
        }.items():
            if not output.Fields & flag:
                setattr(output, field, getattr(self.printers[name], field))
        if self.adjusted_paper is not None:
            output.PaperWidth, output.PaperLength = self.adjusted_paper
        self.merged.append(copy.deepcopy(output))
        return self.merge_result

    def GetPrinter(self, handle, level):
        self._fail("GetPrinter")
        assert level == 2
        name = self.handles[handle]
        return {
            "pDevMode": copy.deepcopy(self.printers[name]),
            "Status": self.status,
            "cJobs": sum(job["pPrinterName"] == name for job in self.jobs.values()),
        }

    def queue_job(self, printer, title):
        assert printer in self.printers
        identifier = self.next_job
        self.next_job += 1
        self.jobs[identifier] = {
            "JobId": identifier,
            "pPrinterName": printer,
            "pDocument": title,
            "pUserName": "Windows service account",
            "Status": 8,  # JOB_STATUS_SPOOLING
            "TotalPages": 0,
            "PagesPrinted": 0,
            "pDevMode": copy.deepcopy(self.printers[printer]),
            "Submitted": datetime.now(timezone.utc),
        }
        return identifier

    def GetJob(self, handle, identifier, level):
        self._fail("GetJob")
        assert level == 2
        job = self.jobs.get(identifier)
        if job is None or job["pPrinterName"] != self.handles[handle]:
            raise WindowsError(87, "GetJob", "The parameter is incorrect")
        scheduled = self.completions.get(identifier)
        if scheduled is not None and job["Status"] == 0 and time.monotonic() >= scheduled[0]:
            job.update(Status=128, PagesPrinted=scheduled[1])
            del self.completions[identifier]
        return copy.deepcopy(job)

    def complete_after(self, identifier, pages, delay):
        self.jobs[identifier]["TotalPages"] = pages
        self.completions[identifier] = (time.monotonic() + delay, pages)

    def SetJob(self, handle, identifier, level, info, command):
        self._fail("SetJob")
        assert level == 0 and info is None and command == 5
        self.GetJob(handle, identifier, 2)
        if self.delayed_delete:
            self.jobs[identifier]["Status"] = 4  # JOB_STATUS_DELETING
        else:
            del self.jobs[identifier]

    def DeviceCapabilities(self, name, port, capability, mode=None):
        self._fail("DeviceCapabilities")
        assert name in self.printers and isinstance(port, str)
        if capability == 32 and self.color < 0:
            raise WindowsError(87, "DeviceCapabilities", "The driver did not provide color capabilities")
        if capability == 31:
            rate = self.print_rates[(mode or self.printers[name]).Color]
            if rate < 0:
                raise WindowsError(87, "DeviceCapabilities", "The driver did not provide a nominal print rate")
            return rate
        return {
            32: self.color,
            2: tuple(paper for paper, _, _ in self.forms),
            3: tuple(copy.deepcopy(size) for _, size, _ in self.forms),
            16: tuple(name for _, _, name in self.forms),
            13: tuple({"xdpi": x, "ydpi": y} for x, y in self.resolutions),
            6: self.bins,
            35: self.media_types,
        }[capability]


class RegistryKey:
    def __init__(self, registry, sid):
        self.registry = registry
        self.sid = sid
        self.closed = False

    def __enter__(self):
        self.registry.open_keys.add(self)
        return self

    def __exit__(self, *exc):
        self.closed = True
        self.registry.open_keys.remove(self)


class Registry:
    HKEY_USERS = 0x80000003
    KEY_READ = 0x20019

    def __init__(self, profiles=None):
        self.profiles = profiles or {}
        self.open_keys = set()
        self.visited = []

    def EnumKey(self, root, index):
        assert root == self.HKEY_USERS
        try:
            return list(self.profiles)[index]
        except IndexError:
            raise OSError("No more data") from None

    def OpenKey(self, root, path, reserved, access):
        assert root == self.HKEY_USERS and reserved == 0 and access == self.KEY_READ
        sid, suffix = path.split("\\", 1)
        assert suffix == r"Software\Microsoft\Windows NT\CurrentVersion\Windows"
        self.visited.append(sid)
        if isinstance(self.profiles[sid], OSError):
            raise self.profiles[sid]
        return RegistryKey(self, sid)

    def QueryValueEx(self, key, name):
        assert not key.closed and name == "Device"
        value = self.profiles[key.sid]
        return value, 1 if isinstance(value, str) else 4
