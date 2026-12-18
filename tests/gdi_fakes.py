"""A stateful GDI print device that paints real Pillow pixels instead of touching a printer."""

import copy
from types import SimpleNamespace

from PIL import Image

from tests.windows_fakes import WindowsError


class PrintJob:
    def __init__(self, title, identifier):
        self.title = title
        self.identifier = identifier
        self.state = "printing"
        self.page_colors = []
        self.last_page = None
        self.sheets = 0
        self.started_pages = 0
        self.transfers = []


class DIB:
    def __init__(self, backend, image):
        self.backend = backend
        self.image = image

    def draw(self, handle, rectangle):
        self.backend.fail("draw")
        device = self.backend.devices[handle]
        device._live()
        assert device.page is not None
        left, top, right, bottom = rectangle
        assert right > left and bottom > top
        with self.image.resize((right - left, bottom - top), Image.Resampling.NEAREST) as stretched:
            device.page.paste(stretched, (left, top))
        device.job.transfers.append(rectangle)


class Device:
    def __init__(self, backend, handle):
        self.backend = backend
        self.handle = handle
        self.mode = None
        self.printer = None
        self.deleted = False
        self.job = None
        self.page = None

    def _live(self):
        assert not self.deleted

    def CreatePrinterDC(self, printer):
        self._live()
        self.backend.fail("CreatePrinterDC")
        self.printer = printer
        self.mode = copy.deepcopy(self.backend.spooler.printers[printer])

    def GetDeviceCaps(self, index):
        self._live()
        assert self.mode is not None
        self.backend.fail("GetDeviceCaps")
        forms = {
            1: (2159, 2794),
            5: (2159, 3556),
            8: (2970, 4200),
            9: (2100, 2970),
            11: (1480, 2100),
            70: (1050, 1480),
        }
        forms.update({paper: (size["x"], size["y"]) for paper, size, _ in self.backend.spooler.forms})
        width, height = forms.get(self.mode.PaperSize, (self.mode.PaperWidth, self.mode.PaperLength))
        width, height = sorted((width, height))
        if self.mode.Orientation == 2:
            width, height = height, width
        dpi_x, dpi_y = self.backend.dpi
        if self.mode.Fields & 0x400 and self.mode.PrintQuality > 0:
            dpi_x, dpi_y = self.mode.PrintQuality, self.mode.YResolution
        pixels = (round(width * dpi_x / 254), round(height * dpi_y / 254))
        area = self.backend.imageable_override or pixels
        left, top = self.backend.physical_offsets
        if self.mode.PaperSize in self.backend.margins_by_paper:
            left, top, right, bottom = self.backend.margins_by_paper[self.mode.PaperSize]
            if self.mode.Orientation == 2:
                left, top, right, bottom = bottom, left, top, right
            area = pixels[0] - left - right, pixels[1] - top - bottom
        values = {88: dpi_x, 90: dpi_y, 8: area[0], 10: area[1], 110: pixels[0], 111: pixels[1], 112: left, 113: top}
        return self.backend.capability_overrides.get(index, values[index])

    def StartDoc(self, title):
        self._live()
        self.backend.fail("StartDoc")
        assert self.job is None
        identifier = self.backend.spooler.queue_job(self.printer, title)
        self.backend.spooler.jobs[identifier]["Status"] = 8
        self.backend.spooler.jobs[identifier]["pDevMode"] = copy.deepcopy(self.mode)
        self.job = PrintJob(title, identifier)
        self.backend.jobs.append(self.job)

    def GetSafeHdc(self):
        self._live()
        return self.handle

    def StartPage(self):
        self._live()
        self.backend.fail("StartPage")
        assert self.job is not None
        assert self.job.state == "printing" and self.page is None
        self.job.started_pages += 1
        self.page = Image.new("RGB", (self.GetDeviceCaps(8), self.GetDeviceCaps(10)), "white")

    def GetHandleOutput(self):
        self._live()
        assert self.page is not None
        return self.handle

    def EndPage(self):
        self._live()
        self.backend.fail("EndPage")
        assert self.job is not None and self.mode is not None
        assert self.page is not None
        image = self.page
        if self.mode.Color == 1 or not self.backend.spooler.color:
            with image.convert("L") as grayscale:
                image = grayscale.convert("RGB")
            self.page.close()
        if self.job.last_page is not None:
            self.job.last_page.close()
        self.job.last_page = image
        center = image.getpixel((image.width // 2, image.height // 2))
        self.job.page_colors.extend([center] * self.mode.Copies)
        self.page = None

    def EndDoc(self):
        self._live()
        self.backend.fail("EndDoc")
        assert self.job is not None and self.mode is not None
        assert self.job.state == "printing" and self.page is None
        if self.job.identifier not in self.backend.spooler.jobs:
            raise WindowsError(63, "EndDoc", "The print job was deleted")
        self.job.state = "queued"
        native = self.backend.spooler.jobs[self.job.identifier]
        native["Status"] = 0
        sides = 1 if self.mode.Duplex == 1 else 2
        self.job.sheets = (len(self.job.page_colors) + sides - 1) // sides
        if self.backend.completion_delay_seconds is not None:
            self.backend.spooler.complete_after(
                self.job.identifier, len(self.job.page_colors), self.backend.completion_delay_seconds
            )

    def AbortDoc(self):
        self._live()
        self.backend.fail("AbortDoc")
        assert self.job is not None
        assert self.job.state == "printing"
        self.job.state = "cancelled"
        self.backend.spooler.jobs.pop(self.job.identifier, None)
        if self.page is not None:
            self.page.close()
        self.page = None

    def DeleteDC(self):
        self._live()
        self.deleted = True


class GDI:
    def __init__(self, spooler):
        self.spooler = spooler
        self.dpi = (72, 72)
        self.imageable_override = None
        self.physical_offsets = (0, 0)
        self.margins_by_paper = {}
        self.capability_overrides = {}
        self.devices = {}
        self.jobs = []
        self.failures = {}
        self.hooks = {}
        self.max_raster_width = 0
        self.completion_delay_seconds = None
        self.gui = SimpleNamespace(CreateDC=self.create_custom, DeleteDC=self.delete_raw)
        self.ui = SimpleNamespace(CreateDC=self.create_default, CreateDCFromHandle=self.from_handle)

    def fail(self, operation):
        if operation in self.hooks:
            self.hooks[operation]()
        if operation in self.failures:
            raise self.failures[operation]

    def StartDoc(self, handle, docinfo):
        title, output, datatype, flags = docinfo
        assert output is None and datatype is None and flags == 0
        device = self.devices[handle]
        device.StartDoc(title)
        return device.job.identifier

    def create_default(self):
        handle = 1000 + len(self.devices)
        device = Device(self, handle)
        self.devices[handle] = device
        return device

    def create_custom(self, driver, printer, mode):
        self.fail("CreateDC")
        assert driver == "WINSPOOL" and printer in self.spooler.printers
        assert mode.DriverExtra >= 4
        device = self.create_default()
        device.printer = printer
        device.mode = copy.deepcopy(mode)
        return device.handle

    def from_handle(self, handle):
        self.fail("CreateDCFromHandle")
        return self.devices[handle]

    def delete_raw(self, handle):
        self.devices[handle].DeleteDC()

    def dib(self, image):
        assert image.mode == "RGB" and image.width % 4 == 0
        self.max_raster_width = max(self.max_raster_width, image.width)
        return DIB(self, image)

    def close(self):
        for device in self.devices.values():
            if device.page is not None:
                device.page.close()
        for job in self.jobs:
            if job.last_page is not None:
                job.last_page.close()


class COM:
    def __init__(self):
        self.references = 0

    def CoInitialize(self):
        self.references += 1

    def CoUninitialize(self):
        assert self.references > 0
        self.references -= 1
