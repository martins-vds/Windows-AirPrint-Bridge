"""Physical PDF layout, orientation, and bounded raster bands."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from typing import Any

import pymupdf
from PIL import Image

from .limits import ResourceLimits, check_budget
from .settings import logger

MONOCHROME_MODES = frozenset({"monochrome", "bi-level", "process-monochrome", "auto-monochrome"})


def _render_dpi(config: dict[str, Any]) -> int:
    try:
        value = int(config.get("max_render_dpi") or 300)
    except (ValueError, TypeError):
        logger.warning("Invalid max_render_dpi; using 300")
        return 300
    return max(72, min(1200, value))


@dataclass(frozen=True)
class RenderSettings:
    max_dpi: int
    reverse_page_order: bool
    auto_rotate_to_fit: bool
    max_raster_bytes: int = ResourceLimits().max_raster_bytes

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> RenderSettings:
        return cls(
            _render_dpi(config),
            bool(config.get("reverse_page_order")),
            bool(config.get("auto_rotate_to_fit")),
            ResourceLimits.from_config(config).max_raster_bytes,
        )


def document_geometry(document: pymupdf.Document) -> tuple[tuple[float, float] | None, bool]:
    if not len(document):
        return None, False
    rectangle = document[0].rect
    return (rectangle.width * 25.4 / 72.0, rectangle.height * 25.4 / 72.0), rectangle.width > rectangle.height


def want_landscape(
    requested: int | None,
    media: tuple[float, float] | None,
    document_landscape: bool,
    auto_rotate: bool,
) -> bool:
    media_landscape = media is not None and media[0] > media[1]
    natural = document_landscape and not auto_rotate
    orientations: dict[int | None, bool] = {3: natural, 4: True, 5: True, 6: natural}
    return orientations.get(requested, media_landscape or natural)


def _rotation(page: pymupdf.Page, requested: int | None, match: bool, dc_landscape: bool) -> int:
    reverse: dict[int | None, int] = {6: 180}
    rotation = page.rotation + reverse.get(requested, 0)
    if match and (page.rect.width > page.rect.height) != dc_landscape:
        landscape: dict[int | None, int] = {5: 270}
        rotation += landscape.get(requested, 90)
    return rotation % 360


def prepare_pages(
    document: pymupdf.Document,
    area: tuple[int, int],
    requested: int | None,
    auto_rotate: bool,
    landscape: bool,
) -> None:
    match = auto_rotate or requested in (4, 5) or landscape
    for index in range(len(document)):
        page = document[index]
        page.set_rotation(_rotation(page, requested, match, area[0] > area[1]))


def _fit_scale(native: tuple[float, float], area: tuple[int, int]) -> float:
    width_scale = area[0] / native[0]
    height_scale = area[1] / native[1]
    if width_scale >= 0.95 and height_scale < 0.7:
        logger.warning("Printer reports a truncated label height; preserving its matching physical width")
        return min(1.0, width_scale)
    return min(1.0, width_scale, height_scale)


def _destination(native: tuple[float, float], area: tuple[int, int], scale: float) -> tuple[int, int, int, int]:
    width = round(native[0] * scale)
    width = min(area[0], max(4, width - width % 4))
    height = max(1, round(native[1] * scale))
    left = max(0, (area[0] - width) // 2)
    top = max(0, (area[1] - height) // 2)
    return left, top, left + width, top + height


def _aligned_rgb(image: Image.Image) -> Image.Image:
    remainder = image.width % 4
    if remainder == 0:
        return image
    padded = Image.new("RGB", (image.width + 4 - remainder, image.height), "white")
    try:
        padded.paste(image, (0, 0))
    except BaseException:
        padded.close()
        raise
    return padded


def render_page(
    page: pymupdf.Page,
    dpi: tuple[int, int],
    area: tuple[int, int],
    maximum_dpi: int,
    monochrome: bool,
    *,
    max_bytes: int = ResourceLimits().max_raster_bytes,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    native = page.rect.width * dpi[0] / 72.0, page.rect.height * dpi[1] / 72.0
    scale = _fit_scale(native, area)
    matrix = pymupdf.Matrix(min(dpi[0], maximum_dpi) / 72.0 * scale, min(dpi[1], maximum_dpi) / 72.0 * scale)
    bounds = (page.rect * matrix).irect
    aligned_width = (bounds.width + 3) // 4 * 4
    check_budget(aligned_width * bounds.height * 3, max_bytes, "Rendered PDF page")
    destination = _destination(native, area, scale)
    pixels = page.get_pixmap(matrix=matrix, alpha=False)
    image = Image.frombytes("RGB", (pixels.width, pixels.height), pixels.samples)
    try:
        if monochrome:
            with closing(image), closing(image.convert("L")) as gray:
                image = gray.convert("RGB")
        aligned = _aligned_rgb(image)
        if aligned is not image:
            image.close()
        return aligned, destination
    except BaseException:
        image.close()
        raise


def page_bands(
    image: Image.Image,
    rectangle: tuple[int, int, int, int],
) -> Iterator[tuple[Image.Image, tuple[int, int, int, int]]]:
    left, top, right, bottom = rectangle
    height = bottom - top
    for start in range(0, image.height, 256):
        end = min(image.height, start + 256)
        destination_top = top + round(start * height / image.height)
        destination_bottom = top + round(end * height / image.height)
        if destination_bottom > destination_top:
            yield image.crop((0, start, image.width, end)), (left, destination_top, right, destination_bottom)
