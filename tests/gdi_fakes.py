"""A stateful GDI print device that paints real Pillow pixels instead of touching a printer."""

import copy
from types import SimpleNamespace

from PIL import Image


class PrintJob:
    def __init__(self, title):
        self.title = title
        self.state = "printing"
        self.page_colors = []
        self.last_page = None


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
        pixels = (round(width * dpi_x / 254), round(height * dpi_y / 254))
        pixels = self.backend.imageable_override or pixels
        return {88: dpi_x, 90: dpi_y, 8: pixels[0], 10: pixels[1]}[index]

    def StartDoc(self, title):
        self._live()
        self.backend.fail("StartDoc")
        assert self.job is None
        self.job = PrintJob(title)
        self.backend.jobs.append(self.job)

    def StartPage(self):
        self._live()
        self.backend.fail("StartPage")
        assert self.job is not None
        assert self.job.state == "printing" and self.page is None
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
        if self.mode.Color == 1:
            image = image.convert("L").convert("RGB")
        self.job.last_page = image.copy()
        center = image.getpixel((image.width // 2, image.height // 2))
        self.job.page_colors.extend([center] * self.mode.Copies)
        self.page = None

    def EndDoc(self):
        self._live()
        self.backend.fail("EndDoc")
        assert self.job is not None
        assert self.job.state == "printing" and self.page is None
        self.job.state = "queued"

    def AbortDoc(self):
        self._live()
        assert self.job is not None
        assert self.job.state == "printing"
        self.job.state = "cancelled"
        self.page = None

    def DeleteDC(self):
        self._live()
        self.deleted = True


class GDI:
    def __init__(self, spooler):
        self.spooler = spooler
        self.dpi = (72, 72)
        self.imageable_override = None
        self.devices = {}
        self.jobs = []
        self.failures = {}
        self.max_raster_width = 0
        self.gui = SimpleNamespace(CreateDC=self.create_custom, DeleteDC=self.delete_raw)
        self.ui = SimpleNamespace(CreateDC=self.create_default, CreateDCFromHandle=self.from_handle)

    def fail(self, operation):
        if operation in self.failures:
            raise self.failures[operation]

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
        backend = self

        class DIB:
            def draw(self, handle, rectangle):
                backend.fail("draw")
                device = backend.devices[handle]
                device._live()
                assert device.page is not None
                left, top, right, bottom = rectangle
                assert right > left and bottom > top
                stretched = image.resize((right - left, bottom - top), Image.Resampling.NEAREST)
                device.page.paste(stretched, (left, top))

        return DIB()


class COM:
    def __init__(self):
        self.references = 0

    def CoInitialize(self):
        self.references += 1

    def CoUninitialize(self):
        assert self.references > 0
        self.references -= 1
