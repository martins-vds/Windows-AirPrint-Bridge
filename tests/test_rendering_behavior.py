"""Raster-band partition contracts, independent of the Windows drawing adapter."""

import pymupdf
import pytest
from PIL import Image

from airprint.limits import ResourceLimitExceeded
from airprint.rendering import page_bands, render_page


def test_downscaling_respects_the_raster_budget_in_both_dimensions():
    with pymupdf.open() as document:
        page = document.new_page(width=144, height=216)
        image, _ = render_page(page, (72, 72), (72, 144), 72, False)
        with image:
            assert 0 < image.width <= 72
            assert 0 < image.height <= 144


@pytest.mark.parametrize("size", [(4, 1), (5, 8)])
def test_small_documents_keep_nonempty_pixels_without_enlarging_the_printed_content(size):
    with pymupdf.open() as document:
        page = document.new_page(width=size[0], height=size[1])
        image, (left, top, right, bottom) = render_page(page, (72, 72), (20, 20), 72, False)
        with image:
            assert image.width > 0 and image.height > 0
            assert 0 < right - left <= size[0]
            assert 0 < bottom - top <= size[1]


def test_scaled_bands_partition_source_pixels_and_destination_rows_without_gaps_or_overlap():
    image = Image.new("RGB", (4, 700))
    for row in range(image.height):
        image.paste((row % 256, row // 256, 0), (0, row, image.width, row + 1))
    source_pixels = bytearray()
    next_row = 17
    for band, (left, top, right, bottom) in page_bands(image, (13, 17, 93, 367)):
        assert (left, right) == (13, 93)
        assert top == next_row
        assert bottom > top
        next_row = bottom
        assert band.width == image.width
        source_pixels.extend(band.tobytes())
    assert next_row == 367
    assert source_pixels == image.tobytes()


def test_one_pixel_output_does_not_submit_empty_or_overlapping_destination_bands():
    image = Image.new("RGB", (4, 700), "red")
    rectangles = [rectangle for _, rectangle in page_bands(image, (0, 0, 4, 1))]
    assert rectangles == [(0, 0, 4, 1)]


@pytest.mark.parametrize(
    "dpi,area,maximum,expected",
    [
        (72, (64, 32), 6144, (64, 32)),
        (72, (64, 32), 6143, None),
        (144, (128, 64), 24576, (128, 64)),
        (144, (128, 64), 24575, None),
    ],
)
def test_pdf_raster_budget_is_checked_before_allocating_the_page(dpi, area, maximum, expected, monkeypatch):
    allocated = []
    original = pymupdf.Page.get_pixmap

    def retain_allocation(page, *args, **kwargs):
        allocated.append(page)
        return original(page, *args, **kwargs)

    monkeypatch.setattr(pymupdf.Page, "get_pixmap", retain_allocation)
    with pymupdf.open() as document:
        page = document.new_page(width=64, height=32)
        if expected is not None:
            image, _ = render_page(page, (dpi, dpi), area, dpi, False, max_bytes=maximum)
            try:
                assert image.size == expected
                assert image.getpixel((0, 0)) == (255, 255, 255)
            finally:
                image.close()
        else:
            with pytest.raises(ResourceLimitExceeded, match="Rendered PDF"):
                render_page(page, (dpi, dpi), area, dpi, False, max_bytes=maximum)
            assert not allocated
