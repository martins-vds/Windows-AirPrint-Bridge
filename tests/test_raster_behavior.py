"""Raster-format and rendered-PDF contracts, without renderer mocks."""

import struct

import pymupdf
import pytest

import airprint_bridge as bridge
from airprint.limits import ResourceLimitExceeded, ResourceLimits


@pytest.mark.parametrize(
    "packet,width,height,channels,background,pixels,consumed",
    [
        (b"\x01\x01\x10\x20\x30", 2, 2, 3, 255, b"\x10\x20\x30" * 4, 5),
        (b"\x00\xff\x11\x22", 2, 1, 1, 255, b"\x11\x22", 4),
        (b"\x00\x00\x11\x80", 3, 1, 1, 255, b"\x11\xff\xff", 4),
        (b"\x00\x7f\x55", 2, 1, 1, 255, b"\x55\x55", 3),
        (b"\x00\xfe\x11\x22", 3, 1, 1, 255, b"\x11\x22\xff", 4),
        (b"\x00\x00\x11\x22", 1, 1, 3, 255, b"\xff\xff\xff", 2),
        (b"\xff\x80tail", 2, 2, 1, 0, b"\x00" * 4, 2),
        (b"", 2, 2, 1, 255, b"", 0),
        (b"\x00", 2, 1, 1, 0, b"\x00\x00", 1),
        (b"\x00\xff\x11\x22\x00\x00\x33", 2, 2, 1, 255, b"\x11\x22\x33\xff", 7),
        (b"\x00\x00\x11\x01\x00\x22\xff\x00\x33", 1, 4, 1, 255, b"\x11\x22\x22\x33", 9),
        (b"\x00\x81" + bytes(range(128)), 128, 1, 1, 255, bytes(range(128)), 130),
    ],
)
def test_packbits_pixel_runs_and_consumed_stream_position(
    packet, width, height, channels, background, pixels, consumed
):
    decoded, offset = bridge._decode_packbits_raster_page(b"prefix" + packet, 6, width, height, channels, background)
    assert decoded == pixels
    assert offset == 6 + consumed


def test_unspecified_packbits_background_is_white():
    assert bridge._decode_packbits_raster_page(b"\x00\x80", 0, 3, 1, 1) == (b"\xff\xff\xff", 2)


def raster_file(kind, *, width=32, height=32, dpi=300, bits=8, color_space=0, body=b"\x1f\x80", count=1):
    x_dpi, y_dpi = dpi if isinstance(dpi, tuple) else (dpi, dpi)
    if kind == "URF":
        header = bytearray(32)
        header[0:2] = bytes([bits, color_space])
        for offset, value in [(12, width), (16, height), (20, x_dpi)]:
            struct.pack_into("!I", header, offset, value)
        return b"UNIRAST\x00" + struct.pack("!I", count) + header + body
    header = bytearray(1796)
    for offset, value in [
        (276, x_dpi),
        (280, y_dpi),
        (372, width),
        (376, height),
        (384, min(8, bits)),
        (388, bits),
        (392, (width * bits + 7) // 8),
        (400, color_space),
        (420, max(1, bits // 8)),
    ]:
        struct.pack_into("!I", header, offset, value)
    return b"RaS2" + header + body


@pytest.mark.parametrize("kind,second_dpi,second_size", [("URF", 144, (36, 72)), ("PWG", (144, 72), (36, 144))])
def test_each_raster_page_keeps_its_physical_size_when_resolution_changes(tmp_path, kind, second_dpi, second_size):
    first = raster_file(kind, width=72, height=144, dpi=72, count=2, body=b"\x8f\x47\x00")
    second = raster_file(kind, width=72, height=144, dpi=second_dpi, body=b"\x8f\x47\xff")
    source = tmp_path / f"mixed-resolution.{kind.lower()}"
    source.write_bytes(first + second[12 if kind == "URF" else 4 :])
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pymupdf.open(convert(str(source))) as document:
        assert len(document) == 2
        assert tuple(document[0].rect)[2:] == pytest.approx((72, 144))
        assert tuple(document[1].rect)[2:] == pytest.approx(second_size)
        assert document[0].get_pixmap().pixel(10, 10) == (0, 0, 0)
        assert document[1].get_pixmap().pixel(10, 10) == (255, 255, 255)


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("truncation", ["partial-header", "empty-page", "partial-page"])
def test_a_truncated_last_page_does_not_produce_a_partial_document(tmp_path, caplog, kind, truncation):
    source = tmp_path / f"truncated-last-page.{kind.lower()}"
    first = raster_file(kind, count=2)
    last = raster_file(kind, body=b"\x00\x80" if truncation == "partial-page" else b"")
    tail = last[12 if kind == "URF" else 4 :]
    source.write_bytes(first + (tail[:-1] if truncation == "partial-header" else tail))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert not source.with_suffix(".pdf").exists()
    assert any(record.exc_info for record in caplog.records)


def test_a_missing_declared_urf_page_does_not_produce_a_partial_document(tmp_path, caplog):
    source = tmp_path / "missing-page.urf"
    source.write_bytes(raster_file("URF", count=2))
    assert bridge.convert_urf_to_pdf(str(source)) == str(source)
    assert not source.with_suffix(".pdf").exists()
    assert any("page count" in str(record.exc_info[1]) for record in caplog.records if record.exc_info)


def test_urf_cmyk_white_runs_remain_uninked_white_in_the_pdf(tmp_path):
    source = tmp_path / "cmyk-white.urf"
    source.write_bytes(raster_file("URF", bits=32, color_space=6))
    with pymupdf.open(bridge.convert_urf_to_pdf(str(source))) as document:
        assert len(document) == 1
        assert document[0].get_pixmap().pixel(1, 1) == (255, 255, 255)


@pytest.mark.parametrize(
    "size,dpi,bits,color_space,body,physical,color",
    [
        pytest.param(
            (2480, 3507),
            300,
            8,
            0,
            b"\xff\x80" * 13 + b"\xb2\x80",
            (595.2, 841.68),
            (255, 255, 255),
            id="full-a4-300dpi",
        ),
        pytest.param(
            (600, 1200),
            600,
            24,
            1,
            (b"\xff" + b"\x7f\x10\x20\x30" * 4 + b"\x57\x10\x20\x30") * 4
            + b"\xaf"
            + b"\x7f\x10\x20\x30" * 4
            + b"\x57\x10\x20\x30",
            (72, 144),
            (16, 32, 48),
            id="rgb-600dpi-one-by-two-inches",
        ),
    ],
)
def test_realistic_urf_pages_preserve_complete_dimensions_and_physical_resolution(
    tmp_path, size, dpi, bits, color_space, body, physical, color
):
    source = tmp_path / "realistic.urf"
    source.write_bytes(
        raster_file("URF", width=size[0], height=size[1], dpi=dpi, bits=bits, color_space=color_space, body=body)
    )
    with pymupdf.open(bridge.convert_urf_to_pdf(str(source))) as document:
        assert len(document) == 1
        page = document[0]
        assert (page.rect.width, page.rect.height) == pytest.approx(physical, abs=0.01)
        bitmap = page.get_pixmap(dpi=72, colorspace=pymupdf.csRGB, alpha=False)
        pixel = bitmap.pixel(bitmap.width // 2, bitmap.height // 2)
        assert all(abs(actual - expected) <= 3 for actual, expected in zip(pixel, color))


@pytest.mark.parametrize(
    "kind,bits,color_space,body,expected",
    [
        ("URF", 8, 0, b"\x1f\x1f\x7f", (127, 127, 127)),
        ("URF", 24, 1, b"\x1f\x1f\xff\x00\x00", (255, 0, 0)),
        ("URF", 32, 1, b"\x1f\x1f\x00\xff\x00\xff", (0, 255, 0)),
        ("URF", 32, 6, b"\x1f\x80", (255, 255, 255)),
        ("URF", 32, 6, b"\x1f\x1f\xff\x00\x00\x00", (0, 255, 255)),
        ("PWG", 8, 3, b"\x1f\x80", (255, 255, 255)),
        ("PWG", 8, 3, b"\x1f\x1f\x00", (255, 255, 255)),
        ("PWG", 8, 3, b"\x1f\x1f\xff", (0, 0, 0)),
        ("PWG", 8, 18, b"\x1f\x1f\x00", (0, 0, 0)),
        ("PWG", 8, 18, b"\x1f\x80", (255, 255, 255)),
        ("PWG", 24, 19, b"\x1f\x1f\x00\x00\xff", (0, 0, 255)),
        ("PWG", 32, 19, b"\x1f\x1f\xff\x00\x00\xff", (255, 0, 0)),
    ],
)
def test_converted_pdf_preserves_physical_size_and_pixel_color(tmp_path, kind, bits, color_space, body, expected):
    source = tmp_path / f"raster.{kind.lower()}"
    source.write_bytes(raster_file(kind, bits=bits, color_space=color_space, body=body))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    output = convert(str(source))
    assert output == str(source.with_suffix(".pdf"))
    with pymupdf.open(output) as document:
        assert len(document) == 1
        assert document[0].rect.width == pytest.approx(32 * 72 / 300)
        assert document[0].rect.height == pytest.approx(32 * 72 / 300)
        bitmap = document[0].get_pixmap(dpi=300, colorspace=pymupdf.csRGB, alpha=False)
        pixel = bitmap.pixel(bitmap.width // 2, bitmap.height // 2)
        assert all(abs(actual - wanted) <= 3 for actual, wanted in zip(pixel, expected))


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_multiple_pages_preserve_order_and_only_replace_the_final_filename_suffix(tmp_path, caplog, kind):
    directory = tmp_path / "office.archive"
    directory.mkdir()
    source = directory / f"photo.scan.{kind.lower()}"
    header_size = 12 if kind == "URF" else 4
    first = raster_file(kind, count=2, body=b"\x1f\x1f\x00")
    second = raster_file(kind, body=b"\x1f\x1f\xff")[header_size:]
    source.write_bytes(first + second)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    output = convert(str(source))
    assert output == str(source.with_suffix(".pdf"))
    assert any(kind.casefold() in message.casefold() and output in message for message in caplog.messages)
    with pymupdf.open(output) as document:
        assert len(document) == 2
        for page, expected in zip(document, [0, 255], strict=True):
            image = page.get_pixmap(dpi=300, colorspace=pymupdf.csRGB, alpha=False)
            assert all(abs(channel - expected) <= 3 for channel in image.pixel(16, 16))


def test_urf_declared_page_count_prevents_trailing_data_from_becoming_an_extra_page(tmp_path):
    source = tmp_path / "counted.urf"
    first = raster_file("URF", count=2)
    subsequent = raster_file("URF")[12:]
    source.write_bytes(first + subsequent + subsequent)
    with pymupdf.open(bridge.convert_urf_to_pdf(str(source))) as document:
        assert len(document) == 2


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("width,height", [(0, 32), (32, 0), (32768, 8193)])
def test_invalid_or_unsafe_page_dimensions_leave_original_file(tmp_path, kind, width, height):
    source = tmp_path / f"invalid.{kind.lower()}"
    original = raster_file(kind, width=width, height=height)
    source.write_bytes(original)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    if width and height:
        with pytest.raises(ResourceLimitExceeded, match=f"{width}x{height}"):
            convert(str(source))
    else:
        assert convert(str(source)) == str(source)
    assert source.read_bytes() == original
    assert not source.with_suffix(".pdf").exists()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_a_complete_page_can_use_the_exact_configured_decode_budget(tmp_path, kind):
    source = tmp_path / f"boundary.{kind.lower()}"
    source.write_bytes(raster_file(kind))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    output = convert(str(source), limits=ResourceLimits(max_raster_bytes=1024))
    assert output == str(source.with_suffix(".pdf"))
    with pymupdf.open(output) as document:
        assert document[0].rect.width == pytest.approx(32 * 72 / 300)
        assert document[0].rect.height == pytest.approx(32 * 72 / 300)
        assert document[0].get_pixmap().pixel(1, 1) == (255, 255, 255)


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_unspecified_resolution_keeps_the_complete_page_at_default_dpi(tmp_path, kind):
    source = tmp_path / f"default-resolution.{kind.lower()}"
    source.write_bytes(raster_file(kind, dpi=0))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pymupdf.open(convert(str(source))) as document:
        assert len(document) == 1
        assert document[0].rect.width == pytest.approx(32 * 72 / 300)
        assert document[0].rect.height == pytest.approx(32 * 72 / 300)


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("data", [b"", b"bad format", b"UNIRAST\x00", b"RaS2"])
def test_invalid_headers_and_empty_documents_do_not_claim_conversion(tmp_path, caplog, kind, data):
    source = tmp_path / f"invalid.{kind.lower()}"
    source.write_bytes(data)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    expected = ("no decodable pages",) if kind == "PWG" and data == b"RaS2" else ("header", "expected")
    assert any(
        record.exc_info and all(fragment in str(record.exc_info[1]).casefold() for fragment in expected)
        for record in caplog.records
    )


def test_conversion_write_failure_is_logged_and_returns_original(tmp_path, caplog):
    source = tmp_path / "input.urf"
    source.write_bytes(raster_file("URF"))
    source.with_suffix(".pdf").mkdir()
    assert bridge.convert_urf_to_pdf(str(source)) == str(source)
    assert "conversion failed" in caplog.text.casefold()
    assert any(
        "urf" in record.getMessage().casefold() and str(source) in record.getMessage() and record.exc_info
        for record in caplog.records
    )


@pytest.mark.parametrize("kind,color_space", [("URF", 1), ("PWG", 19)])
def test_four_component_runs_preserve_each_color_and_ignore_unused_alpha(tmp_path, kind, color_space):
    source = tmp_path / f"stripes.{kind.lower()}"
    body = b"\x1f\x0f\xff\x00\x00\x00\x0f\x00\x00\xff\xff"
    source.write_bytes(raster_file(kind, bits=32, color_space=color_space, body=body))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pymupdf.open(convert(str(source))) as document:
        image = document[0].get_pixmap(dpi=300, colorspace=pymupdf.csRGB, alpha=False)
        for x, expected in [(8, (255, 0, 0)), (24, (0, 0, 255))]:
            assert all(abs(actual - wanted) <= 3 for actual, wanted in zip(image.pixel(x, 16), expected))


def test_black_ink_clear_run_produces_pure_white_background(tmp_path):
    source = tmp_path / "white.pwg"
    source.write_bytes(raster_file("PWG", color_space=3))
    with pymupdf.open(bridge.convert_pwg_to_pdf(str(source))) as document:
        image = document[0].get_pixmap(dpi=300, colorspace=pymupdf.csRGB, alpha=False)
        assert image.pixel(16, 16) == (255, 255, 255)


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_long_file_with_wrong_magic_is_not_treated_as_raster(tmp_path, kind):
    source = tmp_path / f"wrong-magic.{kind.lower()}"
    valid = raster_file(kind)
    source.write_bytes(b"X" + valid[1:])
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert not source.with_suffix(".pdf").exists()


@pytest.mark.parametrize("kind,header", [("URF", b"UNIRAST\x00\x00\x00\x00\x00"), ("PWG", b"RaS2")])
def test_valid_file_header_without_pages_is_reported_as_empty(tmp_path, caplog, kind, header):
    source = tmp_path / f"no-pages.{kind.lower()}"
    source.write_bytes(header)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert "no decodable pages" in caplog.text.casefold()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("width,height", [(1, 32), (32, 1)])
def test_one_pixel_dimensions_are_valid(tmp_path, kind, width, height):
    source = tmp_path / f"one-pixel.{kind.lower()}"
    source.write_bytes(raster_file(kind, width=width, height=height, dpi=72))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    output = convert(str(source))
    assert output == str(source.with_suffix(".pdf"))
    with pymupdf.open(output) as document:
        assert len(document) == 1
        assert (document[0].rect.width, document[0].rect.height) == (width, height)


@pytest.mark.parametrize("kind,color_space", [("URF", 1), ("PWG", 19)])
def test_memory_guard_counts_all_color_channels(tmp_path, caplog, kind, color_space):
    source = tmp_path / f"oversized-color.{kind.lower()}"
    first = raster_file(kind, count=2)
    last = raster_file(kind, width=16384, height=5462, bits=24, color_space=color_space)
    source.write_bytes(first + last[12 if kind == "URF" else 4 :])
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pytest.raises(ResourceLimitExceeded, match="16384x5462"):
        convert(str(source))
    assert "16384x5462" in caplog.text
    assert not source.with_suffix(".pdf").exists()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_unsigned_large_dimensions_are_rejected_before_decode_and_reported_accurately(tmp_path, caplog, kind):
    source = tmp_path / f"unsigned-size.{kind.lower()}"
    source.write_bytes(raster_file(kind, width=2**31, height=1))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pytest.raises(ResourceLimitExceeded, match="2147483648x1"):
        convert(str(source))
    assert "2147483648x1" in caplog.text


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_page_without_any_pixel_data_cannot_be_converted(tmp_path, kind):
    source = tmp_path / f"empty.{kind.lower()}"
    source.write_bytes(raster_file(kind, body=b""))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert not source.with_suffix(".pdf").exists()


@pytest.mark.parametrize(
    "data,expected",
    [
        (b"%PDF-1.7", (".pdf", "application/pdf")),
        (b"UNIRAST\x00", (".urf", "image/urf")),
        (b"RaS2", (".pwg", "image/pwg-raster")),
        (b"\xff\xd8\xffdata", (".jpg", "image/jpeg")),
        (b"\x89PNGdata", (".png", "image/png")),
        (b"", (".bin", "application/octet-stream")),
        (b"%PD", (".bin", "application/octet-stream")),
    ],
)
def test_document_type_detection(data, expected):
    assert bridge.detect_file_type(data) == expected
