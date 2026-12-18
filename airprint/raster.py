"""URF/PWG raster decoding and PDF conversion."""

from __future__ import annotations

import math
import struct
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import pymupdf

from .limits import ResourceLimitExceeded, ResourceLimits, check_budget
from .settings import MAGIC_JPEG, MAGIC_PDF, MAGIC_PNG, MAGIC_PWG, MAGIC_URF, logger

if TYPE_CHECKING:
    from PIL import Image

_FILE_TYPES = (
    (MAGIC_PDF, ".pdf", "application/pdf"),
    (MAGIC_URF, ".urf", "image/urf"),
    (MAGIC_PWG, ".pwg", "image/pwg-raster"),
    (MAGIC_JPEG, ".jpg", "image/jpeg"),
    (MAGIC_PNG, ".png", "image/png"),
)
_MAX_PAGE_BYTES = 256 * 1024 * 1024


def detect_file_type(data: bytes) -> tuple[str, str]:
    return next(
        ((extension, mime) for magic, extension, mime in _FILE_TYPES if data.startswith(magic)),
        (".bin", "application/octet-stream"),
    )


def _packbits_run(data: bytes, offset: int, channels: int) -> tuple[bytes | None, int]:
    code = data[offset]
    offset += 1
    if code < 0x80:
        end = offset + channels
        if end > len(data):
            return None, offset
        return data[offset:end] * (code + 1), end
    if code > 0x80:
        end = offset + (257 - code) * channels
        return data[offset:end], min(end, len(data))
    return None, offset


def _packbits_row(data: bytes, offset: int, size: int, channels: int, fill: int) -> tuple[bytes, int]:
    row = bytearray()
    while len(row) < size and offset < len(data):
        run, offset = _packbits_run(data, offset, channels)
        if not run:
            break
        row.extend(run)
    return bytes(row[:size]).ljust(size, bytes([fill])), offset


def _decode_packbits_raster_page(
    data: bytes,
    offset: int,
    width: int,
    height: int,
    channels: int,
    fill_byte: int = 0xFF,
    *,
    max_bytes: int = ResourceLimits().max_raster_bytes,
) -> tuple[bytes, int]:
    """Decode pixel runs and scanline repeats, padding short rows and clipping oversized runs."""
    page = bytearray()
    rows = 0
    while rows < height and offset < len(data):
        check_budget(width * channels, max_bytes - len(page), "Decoded raster row")
        repeat = data[offset] + 1
        row, offset = _packbits_row(data, offset + 1, width * channels, channels, fill_byte)
        count = min(repeat, height - rows)
        check_budget(len(page) + len(row) * count, max_bytes, "Decoded raster page")
        page.extend(row * count)
        rows += count
    return bytes(page), offset


@dataclass(frozen=True)
class _Pixels:
    mode: str
    channels: int
    background: int = 255
    inverted: bool = False


@dataclass(frozen=True)
class _Page:
    width: int
    height: int
    dpi: tuple[int, int]
    pixels: _Pixels


def _urf_pixels(bits: int, color_space: int) -> _Pixels:
    if bits == 8 or color_space in (0, 4):
        return _Pixels("L", 1)
    if color_space == 6:
        return _Pixels("CMYK", 4, 0)
    return {32: _Pixels("RGBA", 4)}.get(bits, _Pixels("RGB", 3))


def _pwg_pixels(bits: int, color_space: int) -> _Pixels:
    if bits == 8:
        black = color_space == 3
        return _Pixels("L", 1, 0 if black else 255, black)
    return {32: _Pixels("RGBA", 4)}.get(bits, _Pixels("RGB", 3))


def _uint(data: bytes, offset: int) -> int:
    return struct.unpack_from("!I", data, offset)[0]


def _urf_header(header: bytes) -> _Page:
    return _Page(
        _uint(header, 12),
        _uint(header, 16),
        (_uint(header, 20) or 300,) * 2,
        _urf_pixels(header[0], header[1]),
    )


def _pwg_header(header: bytes) -> _Page:
    return _Page(
        _uint(header, 372),
        _uint(header, 376),
        (_uint(header, 276) or 300, _uint(header, 280) or _uint(header, 276) or 300),
        _pwg_pixels(_uint(header, 388), _uint(header, 400)),
    )


_FORMATS = {
    "URF": (b"UNIRAST\x00", 12, 32, _urf_header),
    "PWG": (MAGIC_PWG, 4, 1796, _pwg_header),
}


def _validate_header(data: bytes, magic: bytes, size: int) -> None:
    if not data.startswith(magic) or len(data) < size:
        raise ValueError(f"Invalid raster file header; expected {magic!r}")


def _validate_page(page: _Page) -> None:
    if min(page.width, page.height) == 0:
        raise ValueError(f"Raster page dimensions must be positive: {page.width}x{page.height}")
    check_budget(
        page.width * page.height * page.pixels.channels, _MAX_PAGE_BYTES, f"Raster page {page.width}x{page.height}"
    )


def _page_image(page: _Page, data: bytes) -> Image.Image:
    from PIL import Image, ImageOps

    row_bytes = page.width * page.pixels.channels
    expected = row_bytes * page.height
    if len(data) != expected:
        raise ValueError(f"Incomplete raster page: expected {expected} decoded bytes, received {len(data)}")
    image = Image.frombytes(page.pixels.mode, (page.width, page.height), data)
    try:
        if page.pixels.inverted:
            converted = ImageOps.invert(image)
            image.close()
            image = converted
        if page.pixels.mode in ("RGBA", "CMYK"):
            converted = image.convert("RGB")
            image.close()
            image = converted
        return image
    except BaseException:
        image.close()
        raise


class _RasterPages(Iterator["tuple[Image.Image, tuple[int, int]]"]):
    def __init__(self, data: bytes, kind: str, max_bytes: int):
        magic, self.offset, self.header_size, self.read_header = _FORMATS[kind]
        _validate_header(data, magic, self.offset)
        self.data = data
        count = _uint(data, 8) if kind == "URF" else 0
        self.limit = count or math.inf
        self.images = 0
        self.remaining = max_bytes

    def __next__(self) -> tuple[Image.Image, tuple[int, int]]:
        if self.images >= self.limit:
            raise StopIteration
        if self.offset == len(self.data):
            if self.limit != math.inf:
                raise ValueError("Raster data ended before its declared page count")
            raise StopIteration
        end = self.offset + self.header_size
        if end > len(self.data):
            raise ValueError("Truncated raster page header")
        page = self.read_header(self.data[self.offset : end])
        _validate_page(page)
        pixels, self.offset = _decode_packbits_raster_page(
            self.data,
            end,
            page.width,
            page.height,
            page.pixels.channels,
            page.pixels.background,
            max_bytes=self.remaining,
        )
        self.remaining -= len(pixels)
        image = _page_image(page, pixels)
        self.images += 1
        return image, page.dpi


def _save_pdf(pages: list[tuple[Image.Image, tuple[int, int]]], path: str) -> None:
    with pymupdf.open() as document:
        for image, dpi in pages:
            with BytesIO() as encoded:
                image.save(encoded, "PDF", dpi=dpi)
                with pymupdf.open(stream=encoded.getvalue(), filetype="pdf") as page:
                    document.insert_pdf(page)
        if not len(document):
            raise ValueError("Raster file has no decodable pages")
        document.save(path, deflate=True)


def _collect_pages(
    data: bytes, kind: str, maximum: int, cleanup: ExitStack
) -> list[tuple[Image.Image, tuple[int, int]]]:
    pages = []
    for image, dpi in _RasterPages(data, kind, maximum):
        cleanup.callback(image.close)
        pages.append((image, dpi))
    return pages


def _convert_raster(path: str, kind: str, limits: ResourceLimits) -> str:
    pdf_path = path.rsplit(".", 1)[0] + ".pdf"
    try:
        with TemporaryDirectory(prefix="airprint_pdf_", dir=Path(path).parent) as directory, ExitStack() as cleanup:
            with open(path, "rb") as source:
                data = source.read(limits.max_request_bytes + 1)
            check_budget(len(data), limits.max_request_bytes, "Raster input")
            pages = _collect_pages(data, kind, limits.max_raster_bytes, cleanup)
            temporary = Path(directory) / "document.pdf"
            _save_pdf(pages, str(temporary))
            temporary.replace(pdf_path)
        logger.info("%s converted to PDF: %s (%d pages)", kind, pdf_path, len(pages))
        return pdf_path
    except ResourceLimitExceeded:
        logger.warning("%s conversion exceeds its resource budget: %s", kind, path, exc_info=True)
        raise
    except Exception:
        logger.exception("%s to PDF conversion failed for %s", kind, path)
        return path


def convert_urf_to_pdf(urf_path: str, *, limits: ResourceLimits | None = None) -> str:
    """Convert Apple Raster to PDF, returning the original path on a logged conversion failure."""
    return _convert_raster(urf_path, "URF", limits or ResourceLimits())


def convert_pwg_to_pdf(pwg_path: str, *, limits: ResourceLimits | None = None) -> str:
    """Convert PWG Raster to PDF, returning the original path on a logged conversion failure."""
    return _convert_raster(pwg_path, "PWG", limits or ResourceLimits())
