"""Print through the Windows entry point into a pixel-producing GDI substitute."""

import json
import sys

import pymupdf
import pytest
import win32gui
import win32print
from PIL import Image, ImageWin

import airprint_bridge as bridge
from airprint.limits import ResourceLimitExceeded
from tests.gdi_fakes import COM, GDI
from tools import manual_print_pdf


@pytest.fixture
def print_device(printer_system, monkeypatch):
    spooler, _, config = printer_system
    backend = GDI(spooler)
    com = COM()
    monkeypatch.setitem(sys.modules, "pythoncom", com)
    monkeypatch.setitem(sys.modules, "win32ui", backend.ui)
    for name, method in vars(backend.gui).items():
        monkeypatch.setattr(win32gui, name, method, raising=False)
    monkeypatch.setattr(win32print, "StartDoc", backend.StartDoc, raising=False)
    monkeypatch.setattr(ImageWin, "Dib", backend.dib)
    try:
        yield spooler, backend, com, config
        assert com.references == 0
        assert all(device.deleted for device in backend.devices.values())
    finally:
        backend.close()


def make_pdf(path, colors=((1, 0, 0),), size=(144, 216)):
    with pymupdf.open() as document:
        for color in colors:
            page = document.new_page(width=size[0], height=size[1])
            page.draw_rect(page.rect, color=None, fill=color)
        document.save(path)
    return str(path)


@pytest.mark.parametrize("failure", [False, True])
def test_manual_pdf_command_uses_the_resource_managed_print_path(print_device, tmp_path, capsys, failure):
    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "manual.pdf")
    if failure:
        device.failures["draw"] = RuntimeError("Device disconnected while drawing")
        with pytest.raises(RuntimeError, match="Device disconnected"):
            manual_print_pdf.main([path, "Canon"])
        assert device.jobs[0].state == "cancelled"
        assert capsys.readouterr().out == ""
    else:
        assert manual_print_pdf.main([path, "Canon"]) == 0
        assert device.jobs[0].state == "queued"
        assert device.jobs[0].page_colors == [(255, 0, 0)]
        assert "spooled" in capsys.readouterr().out.casefold()


@pytest.mark.parametrize("sides,expected_duplex", [(None, 2), ("one-sided", 1), ("two-sided-long-edge", None)])
def test_direct_printing_only_changes_the_driver_sides_when_explicitly_requested(
    print_device, tmp_path, sides, expected_duplex
):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].Duplex = 2
    path = make_pdf(tmp_path / "sides.pdf")
    if expected_duplex is None:
        with pytest.raises(ValueError, match="one-sided"):
            bridge.spool_to_printer(path, "Canon", sides=sides)
        assert not gdi.jobs
    else:
        bridge.spool_to_printer(path, "Canon", sides=sides)
        assert gdi.jobs[0].sheets == 1
        assert windows.jobs[gdi.jobs[0].identifier]["pDevMode"].Duplex == expected_duplex


def test_software_copies_are_collated_without_driver_multiplication(print_device, tmp_path, caplog):
    spooler, device, _, _ = print_device
    spooler.printers["Canon"].Copies = 2
    path = make_pdf(tmp_path / "color.pdf", colors=((1, 0, 0), (0, 0, 1)))
    bridge.spool_to_printer(path, "Canon", copies=3, job_name="  Family photos  ")
    assert len(device.jobs) == 1
    job = device.jobs[0]
    assert job.title == "Family photos"
    assert job.state == "queued"
    assert job.page_colors == [(255, 0, 0), (0, 0, 255)] * 3
    assert any("Canon" in message and "spooled" in message.casefold() for message in caplog.messages)


def test_reverse_page_order_is_applied_to_each_collated_copy(print_device, tmp_path):
    _, device, _, config = print_device
    config.write_text(json.dumps({"reverse_page_order": True}))
    path = make_pdf(tmp_path / "reverse.pdf", colors=((1, 0, 0), (0, 0, 1)))
    bridge.spool_to_printer(path, "Canon", copies=2)
    assert device.jobs[0].title == "reverse.pdf"
    assert device.jobs[0].page_colors == [(0, 0, 255), (255, 0, 0)] * 2


@pytest.mark.parametrize("color_mode", ["monochrome", " BI-LEVEL ", "process-monochrome", "auto-monochrome"])
def test_monochrome_modes_produce_gray_pixels_even_when_driver_defaults_cannot_be_read(
    print_device, tmp_path, color_mode
):
    spooler, device, _, _ = print_device
    spooler.failures["DocumentProperties"] = OSError("Driver initialization unavailable")
    spooler.failures["GetPrinter"] = OSError("DEVMODE unavailable")
    path = make_pdf(tmp_path / "mono.pdf")
    bridge.spool_to_printer(path, "Canon", color_mode=color_mode)
    red, green, blue = device.jobs[0].page_colors[0]
    assert red == green == blue
    assert 20 < red < 230


def test_auto_detected_document_size_preserves_physical_dimensions(print_device, tmp_path):
    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "size.pdf")
    bridge.spool_to_printer(path, "Canon")
    image = device.jobs[0].last_page
    assert image.size == (144, 216)
    assert image.getpixel((1, 1)) == (255, 0, 0)
    assert image.getpixel((142, 214)) == (255, 0, 0)


def test_label_height_driver_bug_does_not_shrink_a_matching_width(print_device, tmp_path, caplog):
    _, device, _, _ = print_device
    device.imageable_override = (144, 70)
    path = make_pdf(tmp_path / "label.pdf")
    bridge.spool_to_printer(path, "Canon")
    assert device.jobs[0].last_page.size == (144, 70)
    assert device.jobs[0].last_page.getpixel((1, 35)) == (255, 0, 0)
    assert device.jobs[0].last_page.getpixel((142, 35)) == (255, 0, 0)
    assert any("truncated" in message.casefold() and "height" in message.casefold() for message in caplog.messages)


def test_label_height_workaround_does_not_enlarge_content_on_wider_paper(print_device, tmp_path):
    _, device, _, _ = print_device
    device.imageable_override = (288, 70)
    path = make_pdf(tmp_path / "wide-label.pdf")
    bridge.spool_to_printer(path, "Canon")
    image = device.jobs[0].last_page
    assert image.getpixel((10, 35)) == (255, 255, 255)
    assert image.getpixel((80, 35)) == (255, 0, 0)
    assert image.getpixel((210, 35)) == (255, 0, 0)
    assert image.getpixel((280, 35)) == (255, 255, 255)


def test_oversized_page_shrinks_to_fit_without_stretching(print_device, tmp_path):
    _, device, _, _ = print_device
    device.imageable_override = (72, 144)
    path = make_pdf(tmp_path / "large.pdf")
    bridge.spool_to_printer(path, "Canon")
    image = device.jobs[0].last_page
    assert image.getpixel((36, 10)) == (255, 255, 255)
    assert image.getpixel((36, 20)) == (255, 0, 0)
    assert image.getpixel((36, 120)) == (255, 0, 0)
    assert image.getpixel((36, 135)) == (255, 255, 255)


def test_landscape_paper_and_reverse_portrait_rotation_have_observable_output(print_device, tmp_path):
    _, device, _, _ = print_device
    path = tmp_path / "corners.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=144, height=216)
        page.draw_rect((0, 0, 72, 108), color=None, fill=(1, 0, 0))
        page.draw_rect((72, 108, 144, 216), color=None, fill=(0, 0, 1))
        document.save(path)
    bridge.spool_to_printer(str(path), "Canon", orientation_requested=6)
    image = device.jobs[0].last_page
    assert image.size == (144, 216)
    assert image.getpixel((30, 30)) == (0, 0, 255)
    assert image.getpixel((110, 180)) == (255, 0, 0)


def test_uneven_pixel_width_and_multiple_bands_preserve_all_rows(print_device, tmp_path):
    _, device, _, _ = print_device
    path = tmp_path / "bands.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=145, height=700)
        for top, bottom, color in [(0, 256, (1, 0, 0)), (256, 512, (0, 1, 0)), (512, 700, (0, 0, 1))]:
            page.draw_rect((0, top, 145, bottom), color=None, fill=color)
        document.save(path)
    bridge.spool_to_printer(str(path), "Canon")
    image = device.jobs[0].last_page
    assert image.size == (145, 700)
    for y, color in [
        (0, (255, 0, 0)),
        (255, (255, 0, 0)),
        (256, (0, 255, 0)),
        (511, (0, 255, 0)),
        (512, (0, 0, 255)),
        (699, (0, 0, 255)),
    ]:
        assert image.getpixel((20, y)) == color
    colors = image.getcolors(maxcolors=16)
    assert colors is not None
    assert {color for _, color in colors} <= {(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 255)}


@pytest.mark.parametrize("operation", ["GetDeviceCaps", "StartDoc", "StartPage", "draw", "EndPage", "EndDoc"])
def test_print_failure_cancels_started_jobs_and_releases_resources(print_device, tmp_path, caplog, operation):
    _, device, _, _ = print_device
    device.failures[operation] = RuntimeError("Device unavailable")
    path = make_pdf(tmp_path / "failure.pdf")
    with pytest.raises(RuntimeError, match="Device unavailable"):
        bridge.spool_to_printer(path, "Canon")
    assert len(device.jobs) == (0 if operation in ("GetDeviceCaps", "StartDoc") else 1)
    assert all(job.state == "cancelled" for job in device.jobs)
    assert any(
        path in record.getMessage()
        and "print" in record.getMessage().replace(path, "").casefold()
        and record.exc_info
        and str(record.exc_info[1]) == "Device unavailable"
        for record in caplog.records
    )


@pytest.mark.parametrize("operation", ["CreateDC", "CreateDCFromHandle"])
def test_custom_dc_failure_falls_back_to_driver_defaults_without_leaking_handles(
    print_device, tmp_path, caplog, operation
):
    _, device, _, _ = print_device
    device.failures[operation] = OSError("Custom DC unavailable")
    path = make_pdf(tmp_path / "fallback.pdf")
    bridge.spool_to_printer(path, "Canon")
    assert len(device.jobs) == 1
    assert device.jobs[0].state == "queued"
    assert device.jobs[0].page_colors == [(255, 0, 0)]
    assert any(
        "dc" in record.getMessage().casefold()
        and record.exc_info
        and str(record.exc_info[1]) == "Custom DC unavailable"
        for record in caplog.records
    )


def test_default_dc_initialization_failure_also_releases_the_created_dc(print_device, tmp_path):
    _, device, _, _ = print_device
    device.failures["CreateDC"] = OSError("Custom DC unavailable")
    device.failures["CreatePrinterDC"] = OSError("Default DC unavailable")
    path = make_pdf(tmp_path / "no-dc.pdf")
    with pytest.raises(OSError, match="Default DC unavailable"):
        bridge.spool_to_printer(path, "Canon")
    assert device.jobs == []


def test_unreadable_document_does_not_create_a_printer_job(print_device, tmp_path):
    _, device, _, _ = print_device
    with pytest.raises(pymupdf.FileNotFoundError):
        bridge.spool_to_printer(str(tmp_path / "missing.pdf"), "Canon")
    assert device.jobs == []
    assert device.devices == {}


@pytest.mark.parametrize("failure", [False, True])
def test_printing_releases_page_and_band_pixels_even_if_drawing_fails(print_device, tmp_path, monkeypatch, failure):
    _, device, _, _ = print_device
    allocated = []
    original = Image.frombytes
    original_dib = ImageWin.Dib

    def retain_page(*args, **kwargs):
        image = original(*args, **kwargs)
        allocated.append(image)
        return image

    def retain_band(image):
        allocated.append(image)
        return original_dib(image)

    monkeypatch.setattr(Image, "frombytes", retain_page)
    monkeypatch.setattr(ImageWin, "Dib", retain_band)
    if failure:
        device.failures["draw"] = RuntimeError("Device disconnected while drawing")
    path = make_pdf(tmp_path / "owned-images.pdf")
    if failure:
        with pytest.raises(RuntimeError, match="Device disconnected"):
            bridge.spool_to_printer(path, "Canon")
    else:
        bridge.spool_to_printer(path, "Canon")
    assert allocated
    for image in allocated:
        with pytest.raises(ValueError, match="closed"):
            image.getpixel((0, 0))


def test_configured_pdf_budget_aborts_the_job_and_releases_windows_resources(print_device, tmp_path):
    _, device, _, config = print_device
    config.write_text(json.dumps({"max_raster_bytes": 100}))
    path = make_pdf(tmp_path / "budget.pdf")
    with pytest.raises(ResourceLimitExceeded, match="Rendered PDF"):
        bridge.spool_to_printer(path, "Canon")
    assert device.jobs[0].state == "cancelled"


@pytest.mark.parametrize("requested,expected", [(0, 1), (-1, 1), (100, 99)])
def test_copy_limits_control_the_number_of_physical_pages(print_device, tmp_path, requested, expected):
    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "copies.pdf", size=(8, 12))
    bridge.spool_to_printer(path, "Canon", copies=requested)
    assert device.jobs[0].page_colors == [(255, 0, 0)] * expected


@pytest.mark.parametrize(
    "requested,expected", [(1, 72), (0, 300), (None, 300), ("invalid", 300), ([1], 300), (10000, 1200), (600, 600)]
)
def test_render_dpi_limits_bound_gdi_raster_width_without_changing_physical_output(
    print_device, tmp_path, caplog, requested, expected
):
    _, device, _, config = print_device
    device.dpi = (2400, 2400)
    config.write_text(json.dumps({"max_render_dpi": requested}))
    path = make_pdf(tmp_path / "resolution.pdf", size=(72, 72))
    bridge.spool_to_printer(path, "Canon")
    assert device.max_raster_width == expected
    assert device.jobs[0].last_page.size == (2400, 2400)
    assert device.jobs[0].last_page.getpixel((1200, 1200)) == (255, 0, 0)
    if requested == "invalid" or isinstance(requested, list):
        assert any(
            record.levelname == "WARNING" and "max_render_dpi" in record.getMessage().casefold()
            for record in caplog.records
        )


def test_distinct_horizontal_and_vertical_printer_dpi_preserve_physical_size(print_device, tmp_path):
    _, device, _, config = print_device
    device.dpi = (144, 72)
    config.write_text(json.dumps({"max_render_dpi": 72}))
    path = make_pdf(tmp_path / "anisotropic.pdf")
    bridge.spool_to_printer(path, "Canon")
    image = device.jobs[0].last_page
    assert image.size == (288, 216)
    assert image.getpixel((2, 2)) == (255, 0, 0)
    assert image.getpixel((285, 213)) == (255, 0, 0)


@pytest.mark.parametrize("height,edge_color", [(200, (255, 0, 0)), (210, (255, 255, 255))])
def test_label_protection_thresholds_distinguish_truncated_from_small_paper(print_device, tmp_path, height, edge_color):
    _, device, _, _ = print_device
    device.imageable_override = (190, height)
    path = make_pdf(tmp_path / "threshold.pdf", size=(200, 300))
    bridge.spool_to_printer(path, "Canon")
    assert device.jobs[0].last_page.getpixel((1, height // 2)) == edge_color


def _corner_pdf(path, size=(144, 216), rotation=0):
    with pymupdf.open() as document:
        width, height = size
        page = document.new_page(width=width, height=height)
        page.draw_rect((0, 0, width / 2, height / 2), color=None, fill=(1, 0, 0))
        page.draw_rect((width / 2, height / 2, width, height), color=None, fill=(0, 0, 1))
        page.set_rotation(rotation)
        document.save(path)
    return str(path)


@pytest.mark.parametrize(
    "intrinsic,requested,top_right,bottom_left",
    [(270, 6, (255, 0, 0), (0, 0, 255)), (180, 4, (0, 0, 255), (255, 0, 0))],
)
def test_requested_orientation_combines_with_existing_pdf_rotation(
    print_device, tmp_path, intrinsic, requested, top_right, bottom_left
):
    _, device, _, _ = print_device
    path = _corner_pdf(tmp_path / "already-rotated.pdf", rotation=intrinsic)
    bridge.spool_to_printer(path, "Canon", orientation_requested=requested)
    image = device.jobs[0].last_page
    assert image.size == (216, 144)
    assert image.getpixel((180, 30)) == top_right
    assert image.getpixel((30, 110)) == bottom_left


@pytest.mark.parametrize("requested", [None, 4, 5, 6])
def test_square_paper_does_not_add_an_unrequested_quarter_turn(print_device, tmp_path, requested):
    _, device, _, _ = print_device
    path = _corner_pdf(tmp_path / "square.pdf", size=(144, 144))
    bridge.spool_to_printer(path, "Canon", orientation_requested=requested)
    image = device.jobs[0].last_page
    assert image.size == (144, 144)
    assert image.getpixel((20, 20)) == ((0, 0, 255) if requested == 6 else (255, 0, 0))
    expected_orientation = 2 if requested in (4, 5) else 1
    assert {dc.mode.Orientation for dc in device.devices.values()} == {expected_orientation}


def test_horizontal_detail_uses_the_horizontal_printer_resolution(print_device, tmp_path):
    _, device, _, config = print_device
    device.dpi = (144, 72)
    config.write_text(json.dumps({"max_render_dpi": 300}))
    path = tmp_path / "fine-detail.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=24, height=36)
        for x in range(24):
            page.draw_rect((x, 0, x + 0.5, 36), color=None, fill=(0, 0, 0))
        document.save(path)
    bridge.spool_to_printer(str(path), "Canon")
    image = device.jobs[0].last_page
    assert image.size == (48, 36)
    assert image.getpixel((10, 10)) == (0, 0, 0)
    assert image.getpixel((11, 10)) == (255, 255, 255)


@pytest.mark.parametrize(
    "orientation,top_right,bottom_left", [(4, (255, 0, 0), (0, 0, 255)), (5, (0, 0, 255), (255, 0, 0))]
)
def test_requested_landscape_direction_preserves_corner_orientation(
    print_device, tmp_path, orientation, top_right, bottom_left
):
    _, device, _, _ = print_device
    path = _corner_pdf(tmp_path / "landscape.pdf")
    bridge.spool_to_printer(path, "Canon", orientation_requested=orientation)
    image = device.jobs[0].last_page
    assert image.size == (216, 144)
    assert image.getpixel((180, 30)) == top_right
    assert image.getpixel((30, 110)) == bottom_left


@pytest.mark.parametrize("orientation,size", [(None, (144, 72)), (3, (72, 144)), (6, (72, 144))])
def test_explicit_landscape_stock_and_portrait_hints_control_the_physical_sheet(
    print_device, tmp_path, orientation, size
):
    _, device, _, _ = print_device
    path = _corner_pdf(tmp_path / "wide-stock.pdf", size=(72, 144))
    bridge.spool_to_printer(path, "Canon", media_size_mm=(50.8, 25.4), orientation_requested=orientation)
    image = device.jobs[0].last_page
    assert image.size == size
    if orientation is None:
        assert image.getpixel((120, 20)) == (255, 0, 0)
        assert image.getpixel((20, 55)) == (0, 0, 255)
    else:
        assert image.getpixel((15, 20)) == ((0, 0, 255) if orientation == 6 else (255, 0, 0))


def test_custom_stock_preserves_unrelated_native_driver_settings_and_sets_its_dimension_flags(print_device, tmp_path):
    spooler, device, _, _ = print_device
    spooler.printers["Canon"].Fields = 0x1903
    spooler.printers["Canon"].Duplex = 2
    path = make_pdf(tmp_path / "custom-settings.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(25.4, 50.8))
    assert device.jobs[0].last_page.size == (72, 144)
    assert all(dc.mode.Fields & 0x1000 and dc.mode.Duplex == 2 for dc in device.devices.values())


def test_driver_initialization_can_print_when_queue_properties_are_unavailable(print_device, tmp_path):
    spooler, device, _, _ = print_device
    spooler.failures["GetPrinter"] = OSError("Queue properties unavailable")
    path = make_pdf(tmp_path / "initialized-driver.pdf")
    bridge.spool_to_printer(path, "Canon")
    assert device.jobs[0].last_page.size == (144, 216)


@pytest.mark.parametrize("automatic,size", [(False, (216, 144)), (True, (144, 216))])
def test_portrait_hint_preserves_landscape_documents_unless_auto_rotate_is_enabled(
    print_device, tmp_path, automatic, size
):
    _, device, _, config = print_device
    config.write_text(json.dumps({"auto_rotate_to_fit": automatic}))
    path = _corner_pdf(tmp_path / "wide.pdf", size=(216, 144))
    bridge.spool_to_printer(path, "Canon", orientation_requested=3)
    image = device.jobs[0].last_page
    assert image.size == size
    if automatic:
        assert image.getpixel((110, 20)) == (255, 0, 0)
        assert image.getpixel((20, 190)) == (0, 0, 255)
    else:
        assert image.getpixel((20, 20)) == (255, 0, 0)
        assert image.getpixel((190, 120)) == (0, 0, 255)


def test_reverse_portrait_does_not_add_quarter_turns_to_later_landscape_pages(print_device, tmp_path):
    _, device, _, _ = print_device
    path = tmp_path / "mixed-orientations.pdf"
    with pymupdf.open() as document:
        for width, height, color in [(144, 216, (1, 0, 0)), (216, 144, (0, 0, 1))]:
            page = document.new_page(width=width, height=height)
            page.draw_rect(page.rect, color=None, fill=color)
        document.save(path)
    bridge.spool_to_printer(str(path), "Canon", orientation_requested=6)
    image = device.jobs[0].last_page
    assert image.size == (144, 216)
    assert image.getpixel((72, 10)) == (255, 255, 255)
    assert image.getpixel((72, 100)) == (0, 0, 255)
    assert image.getpixel((72, 200)) == (255, 255, 255)


@pytest.mark.parametrize(
    "mode,capability,expected",
    [(None, 0, "gray"), (None, 1, "red"), ("color", 1, "red"), ("auto", 1, "red"), ("vendor-mode", 1, "gray")],
)
def test_explicit_and_default_color_modes_respect_driver_preferences(
    print_device, tmp_path, mode, capability, expected
):
    spooler, device, _, _ = print_device
    spooler.printers["Canon"].Color = 1
    spooler.color = capability
    path = make_pdf(tmp_path / "color-mode.pdf")
    bridge.spool_to_printer(path, "Canon", color_mode=mode)
    red, green, blue = device.jobs[0].page_colors[0]
    if expected == "gray":
        assert red == green == blue
    else:
        assert (red, green, blue) == (255, 0, 0)


def test_monochrome_requests_select_black_only_driver_mode_as_well_as_gray_pixels(print_device, tmp_path):
    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "black-ink.pdf")
    bridge.spool_to_printer(path, "Canon", color_mode="monochrome")
    assert {dc.mode.Color for dc in device.devices.values()} == {1}
    red, green, blue = device.jobs[0].page_colors[0]
    assert red == green == blue


def test_standard_paper_identifiers_are_used_when_the_driver_does_not_enumerate_forms(print_device, tmp_path):
    spooler, device, _, _ = print_device
    spooler.forms = []
    path = make_pdf(tmp_path / "a6.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(105, 148))
    assert {dc.mode.PaperSize for dc in device.devices.values()} == {70}
    assert device.jobs[0].last_page.size == (298, 420)


@pytest.mark.parametrize("media,expected", [((108, 148.5), (306, 421)), ((105, 151.5), (298, 429))])
def test_stock_at_the_form_matching_limit_is_not_silently_substituted_with_smaller_a6(
    print_device, tmp_path, media, expected
):
    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "custom-stock.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=media)
    assert device.jobs[0].last_page.size == expected


@pytest.mark.parametrize("dpi,area", [((0, 72), (144, 216)), ((72, 72), (0, 216))])
def test_invalid_driver_geometry_is_reported_before_starting_a_job(print_device, tmp_path, dpi, area):
    _, device, _, _ = print_device
    device.dpi, device.imageable_override = dpi, area
    path = make_pdf(tmp_path / "invalid-geometry.pdf")
    with pytest.raises(ValueError, match=r"geometry.*dpi=.*area="):
        bridge.spool_to_printer(path, "Canon")
    assert device.jobs == []


def test_a_single_imageable_row_is_valid_even_when_the_driver_truncates_the_paper_height(print_device, tmp_path):
    _, device, _, _ = print_device
    device.imageable_override = (144, 1)
    path = make_pdf(tmp_path / "single-row.pdf")
    bridge.spool_to_printer(path, "Canon")
    assert device.jobs[0].state == "queued"
    assert device.jobs[0].last_page.size == (144, 1)
    assert device.jobs[0].last_page.getpixel((72, 0)) == (255, 0, 0)


def test_printing_on_larger_media_does_not_enlarge_a_small_document(print_device, tmp_path):
    from PIL import Image, ImageChops

    _, device, _, _ = print_device
    path = make_pdf(tmp_path / "larger-paper.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(210, 297))
    image = device.jobs[0].last_page
    bounds = ImageChops.difference(image, Image.new("RGB", image.size, "white")).getbbox()
    assert bounds is not None
    left, top, right, bottom = bounds
    assert (right - left, bottom - top) == (144, 216)
    assert abs((left + right) / 2 - image.width / 2) <= 0.5
    assert abs((top + bottom) / 2 - image.height / 2) <= 0.5


def test_vendor_paper_identifier_is_selected_in_the_native_print_devmode(print_device, tmp_path, caplog):
    spooler, device, _, _ = print_device
    spooler.forms = [(512, {"x": 508, "y": 762}, "Photo stock")]
    path = make_pdf(tmp_path / "vendor-form.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(50.8, 76.2))
    assert {dc.mode.PaperSize for dc in device.devices.values()} == {512}
    assert device.jobs[0].last_page.size == (144, 216)
    assert device.jobs[0].state == "queued"
    assert any("form" in message.casefold() and "512" in message for message in caplog.messages)


def test_driver_negotiated_paper_dimensions_control_the_physical_output(print_device, tmp_path):
    spooler, device, _, _ = print_device
    spooler.adjusted_paper = (500, 750)
    path = make_pdf(tmp_path / "negotiated.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(50.8, 76.2))
    assert device.jobs[0].last_page.size == (142, 213)
    assert device.jobs[0].state == "queued"


@pytest.mark.parametrize("merge_failure", [False, True])
def test_rejected_driver_merge_retains_direct_print_settings(print_device, tmp_path, caplog, merge_failure):
    spooler, device, _, _ = print_device
    if merge_failure:
        spooler.failures["merge_devmode"] = OSError("Driver validation unavailable")
    else:
        spooler.merge_result = -1
    path = make_pdf(tmp_path / "direct.pdf")
    bridge.spool_to_printer(path, "Canon", copies=2)
    assert device.jobs[0].page_colors == [(255, 0, 0)] * 2
    assert device.jobs[0].state == "queued"
    assert any(record.levelname == "WARNING" and "merge" in record.getMessage().casefold() for record in caplog.records)
    if merge_failure:
        assert any(
            record.exc_info and str(record.exc_info[1]) == "Driver validation unavailable" for record in caplog.records
        )


def test_unavailable_driver_forms_use_standard_stock_and_preserve_the_diagnostic_cause(print_device, tmp_path, caplog):
    spooler, device, _, _ = print_device
    spooler.failures["DeviceCapabilities"] = OSError("Forms unavailable")
    path = make_pdf(tmp_path / "fallback-stock.pdf")
    bridge.spool_to_printer(path, "Canon", media_size_mm=(105, 148), color_mode="monochrome")
    assert device.jobs[0].last_page.size == (298, 420)
    assert any(
        record.exc_info
        and str(record.exc_info[1]) == "Forms unavailable"
        and "form" in record.getMessage().replace("Forms unavailable", "").casefold()
        for record in caplog.records
    )
