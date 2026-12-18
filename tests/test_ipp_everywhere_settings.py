"""Negotiated Everywhere settings must change the real document/native output."""

import struct

import pymupdf
import pytest

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_client_negotiation import Client
from tests.test_ipp_conformance import _submit, media_collection, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_ipp_multi_operation_jobs import send
from tests.test_printing_behavior import print_device as print_device
from tests.windows_fakes import WindowsError


@pytest.mark.parametrize("base,override", [("color", "monochrome"), ("monochrome", "color")])
@pytest.mark.parametrize("submission", ["print-job", "staged"])
def test_pdf_page_ranges_and_overrides_use_original_page_numbers_for_each_collated_copy(
    running_bridge, print_device, base, override, submission
):
    _, gdi, _, _ = print_device
    with pymupdf.open() as document:
        for color in ((1, 0, 0), (0, 1, 0), (0, 0, 1)):
            page = document.new_page(width=72, height=72)
            page.draw_rect(page.rect, color=color, fill=color)
        data = document.tobytes()
    overrides: tuple[tuple[str, str | bytes, int], ...] = (
        ("overrides", b"", 0x34),
        ("", "pages", 0x4A),
        ("", struct.pack("!ii", 3, 3), 0x33),
    )
    if submission == "staged":
        overrides += (("", "document-numbers", 0x4A), ("", struct.pack("!ii", 1, 1), 0x33))
    overrides += (
        ("", "print-color-mode", 0x4A),
        ("", override, 0x44),
        ("", b"", 0x37),
    )
    with running_bridge() as address:
        client = Client(address)
        assert client.values("page-ranges-supported", 0x22) == [True]
        assert "page-overrides" in client.values("ipp-features-supported", 0x44)
        selectors = client.values("overrides-supported", 0x44)
        assert {"pages", "print-color-mode"}.issubset(selectors)
        if submission == "staged":
            assert "document-numbers" in selectors
        handling = client.values("multiple-document-handling-default", 0x44)[0]
        assert handling in client.values("multiple-document-handling-supported", 0x44)
        attributes = (
            ("copies", 2, 0x21),
            ("print-color-mode", base, 0x44),
            ("multiple-document-handling", handling, 0x44),
            ("page-ranges", struct.pack("!ii", 2, 3), 0x33),
            *overrides,
        )
        if submission == "print-job":
            header, _ = response_groups(client.send(2, job_attributes=attributes, document=data))
        else:
            header, created = response_groups(
                client.send(
                    5,
                    operation_attributes=(("requesting-user-name", "alice", 0x42),),
                    job_attributes=attributes,
                )
            )
            assert header[2] == 0 and not gdi.jobs
            header, _ = send(address, created[2]["job-id"][1][0], data)
        assert header[2] == 0
        colors = gdi.jobs[0].page_colors
        assert len(colors) == 4 and colors[:2] == colors[2:]
        first, second = colors[:2]
        if base == "color":
            assert first == (0, 255, 0)
            assert second[0] == second[1] == second[2] and 20 <= second[0] <= 40
        else:
            assert first[0] == first[1] == first[2] and 140 <= first[0] <= 160
            assert second == (0, 0, 255)


@pytest.mark.parametrize("supported", [True, False])
def test_resolution_negotiation_converts_centimeters_and_rejects_unavailable_native_modes(
    running_bridge, print_device, pdf_document, supported
):
    windows, gdi, _, _ = print_device
    windows.resolutions = ((127, 127), (254, 127))
    resolution = (100, 50, 4) if supported else (300, 300, 3)
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    2,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=(("printer-resolution", struct.pack("!iiB", *resolution), 0x32),),
                    document=pdf_document,
                ),
            )
        )
        if supported:
            assert header[2] == 0
            assert gdi.jobs[0].last_page.size == (2100, 1485)
        else:
            assert header[2] == 0x040B and not gdi.jobs
            assert groups[5]["printer-resolution"] == (0x32, [resolution])


@pytest.mark.parametrize("low,high", [(0, 1), (2, 1), (-1, 2), (-2, -1)])
def test_invalid_page_ranges_are_rejected_before_creating_output(
    running_bridge, print_device, pdf_document, caplog, low, high
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        header, _ = _submit(
            address, pdf_document, job_attributes=(("page-ranges", struct.pack("!ii", low, high), 0x33),)
        )
        assert header[2] == 0x0400
        assert not gdi.jobs
        assert any("page selectors" in record.getMessage().lower() for record in caplog.records)


def test_a_range_beyond_the_document_completes_without_creating_a_windows_job(
    running_bridge, print_device, pdf_document
):
    _, gdi, _, _ = print_device
    with running_bridge(clock=lambda: 1000.0) as address:
        header, groups = _submit(
            address, pdf_document, job_attributes=(("page-ranges", struct.pack("!ii", 10, 20), 0x33),)
        )
        assert header[2] == 0
        assert groups[2]["job-state"] == (0x23, [9])
        assert groups[2]["job-impressions-completed"] == (0x21, [0])
        assert groups[2]["job-state-reasons"] == (0x44, ["job-completed-successfully"])
        assert groups[2]["date-time-at-completed"][0] == 0x31
        assert groups[2]["date-time-at-completed"][1][0].timestamp() == 1000
        assert not gdi.jobs
        identifier = groups[2]["job-id"][1][0]
        canceled, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert canceled[2] == 0x0404 and not gdi.jobs


@pytest.mark.parametrize("submission", ["print-job", "staged"])
def test_client_can_select_a_driver_resolution_and_normal_output_settings(
    running_bridge, print_device, pdf_document, submission
):
    windows, gdi, _, _ = print_device
    windows.resolutions = ((72, 72), (144, 144))
    with running_bridge() as address:
        client = Client(address)
        supported = client.values("printer-resolution-supported", 0x32)
        assert (144, 144, 3) in supported
        default = client.values("printer-resolution-default", 0x32)[0]
        assert default == (72, 72, 3)
        assert (144, 144, 3) in client.values("pwg-raster-document-resolution-supported", 0x32)
        output = []
        for name, tag in (("output-bin", 0x44), ("finishings", 0x23), ("print-quality", 0x23)):
            default = client.values(name + "-default", tag)[0]
            assert default in client.values(name + "-supported", tag)
            output.append((name, default, tag))
        header, created = response_groups(
            client.send(
                2 if submission == "print-job" else 5,
                operation_attributes=(("requesting-user-name", "alice", 0x42),),
                job_attributes=(("printer-resolution", struct.pack("!iiB", 144, 144, 3), 0x32), *output[:2]),
                document=pdf_document if submission == "print-job" else b"",
            )
        )
        assert header[2] == 0
        if submission == "staged":
            assert not gdi.jobs
            header, _ = send(address, created[2]["job-id"][1][0], pdf_document)
            assert header[2] == 0
        assert gdi.jobs[0].sheets == 1
        assert gdi.jobs[0].last_page.size == (1191, 1684)
        normal, _ = response_groups(client.send(2, job_attributes=(output[2],), document=pdf_document))
        assert normal[2] == 0
        assert gdi.jobs[1].last_page.size == (595, 842)


@pytest.mark.parametrize(
    "native_bin,native_type,expected_bin,expected_type,source_keyword,type_keyword",
    [
        (1, 2, 1, 2, "main", "transparency"),
        (4, 3, 4, 3, "manual", "photographic-glossy"),
        (99, 99, 7, 1, "auto", "stationery"),
        (257, 257, 257, 257, None, None),
    ],
)
def test_negotiated_default_stock_uses_the_selected_native_tray_and_media_type(
    running_bridge,
    print_device,
    pdf_document,
    caplog,
    native_bin,
    native_type,
    expected_bin,
    expected_type,
    source_keyword,
    type_keyword,
):
    windows, gdi, _, _ = print_device
    windows.bins = (7, 1, 4, 257)
    windows.media_types = (1, 2, 3, 257)
    windows.printers["Canon"].DefaultSource = native_bin
    windows.printers["Canon"].MediaType = native_type
    with running_bridge() as address:
        client = Client(address)
        stock = client.values("media-col-default", 0x34)[0]
        source = source_keyword or stock["media-source"][1]
        medium = type_keyword or stock["media-type"][1]
        fields = media_collection(21000, 29700)[:-1] + (
            ("", "media-source", 0x4A),
            ("", source, 0x44),
            ("", "media-type", 0x4A),
            ("", medium, 0x44),
            ("", b"", 0x37),
        )
        header, _ = response_groups(client.send(2, job_attributes=fields, document=pdf_document))
        assert header[2] == 0
        native = windows.jobs[gdi.jobs[0].identifier]["pDevMode"]
        assert (native.DefaultSource, native.MediaType) == (expected_bin, expected_type)
        assert gdi.jobs[0].sheets == 1
        if native_bin == 99:
            warnings = [record.getMessage().lower() for record in caplog.records if record.levelname == "WARNING"]
            assert any("bin" in message and "7" in message for message in warnings)
            assert any("type" in message and "1" in message for message in warnings)


def test_imageable_margins_and_selected_media_survive_driver_default_changes(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    gdi.physical_offsets = (14, 7)
    gdi.imageable_override = (567, 821)
    media = media_collection(21000, 29700)[:-1] + (
        ("", "media-source", 0x4A),
        ("", "auto", 0x44),
        ("", "media-type", 0x4A),
        ("", "stationery", 0x44),
        ("", "media-left-margin", 0x4A),
        ("", 494, 0x21),
        ("", "media-top-margin", 0x4A),
        ("", 247, 0x21),
        ("", b"", 0x37),
    )
    with running_bridge() as address:
        client = Client(address)
        default = client.values("media-col-default", 0x34)[0]
        assert set(default).issubset(client.values("media-col-supported", 0x44))
        for name in ("media-source", "media-type"):
            assert default[name][1] in client.values(name + "-supported", 0x44)
        for name in ("media-left-margin", "media-top-margin", "media-right-margin", "media-bottom-margin"):
            assert default[name][1] in client.values(name + "-supported", 0x21)
        assert default["media-left-margin"] == (0x21, 494)
        assert default["media-top-margin"] == (0x21, 247)
        rejected, _ = response_groups(
            _post(
                address,
                packet(
                    4,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=media[:-2] + (("", 999, 0x21), ("", b"", 0x37)),
                ),
            )
        )
        assert rejected[2] == 0x040B and not gdi.jobs
        header, created = response_groups(
            _post(
                address,
                packet(
                    5,
                    operation_attributes=(
                        ("requesting-user-name", "alice", 0x42),
                        ("ipp-attribute-fidelity", True, 0x22),
                    ),
                    job_attributes=media,
                ),
            )
        )
        assert header[2] == 0
        windows.printers["Canon"].DefaultSource = 4
        windows.printers["Canon"].MediaType = 3
        assert send(address, created[2]["job-id"][1][0], pdf_document)[0][2] == 0
        native = windows.jobs[gdi.jobs[0].identifier]["pDevMode"]
        assert native.DefaultSource == 7 and native.MediaType == 1
        assert gdi.jobs[0].last_page.size == (567, 821)


def test_each_advertised_media_collection_uses_the_matching_portrait_driver_geometry(running_bridge, print_device):
    windows, gdi, _, _ = print_device
    windows.forms.append((1, {"x": 2159, "y": 2794}, "Letter"))
    windows.printers["Canon"].Orientation = 2
    gdi.margins_by_paper = {9: (37, 40, 40, 37), 1: (40, 37, 37, 40)}
    with running_bridge() as address:
        client = Client(address)
        collections = client.values("media-col-database", 0x34)
        by_width = {entry["media-size"][1]["x-dimension"][1]: entry for entry in collections}
        for width, expected in ((21000, (1305, 1411, 1411, 1305)), (21590, (1411, 1305, 1305, 1411))):
            entry = by_width[width]
            actual = tuple(
                entry[name][1]
                for name in ("media-left-margin", "media-top-margin", "media-right-margin", "media-bottom-margin")
            )
            assert actual == expected


@pytest.mark.parametrize("capabilities", [{88: 0}, {90: 0}, {112: -1}, {113: -1}, {8: 596}, {10: 843}])
def test_invalid_driver_geometry_reports_a_native_error_instead_of_advertising_margins(
    running_bridge, print_device, caplog, capabilities
):
    _, gdi, _, _ = print_device
    gdi.capability_overrides = capabilities
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500 and not gdi.jobs
    errors = [str(record.exc_info[1]).lower() for record in caplog.records if record.exc_info]
    assert any("invalid printer imageable margins" in error for error in errors)


def test_capability_queries_do_not_fall_back_to_an_unconfigured_device_after_driver_rejection(
    running_bridge, print_device, caplog
):
    _, gdi, _, _ = print_device
    gdi.failures["CreateDC"] = WindowsError(87, "CreateDC", "The parameter is incorrect")
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500 and not gdi.jobs
    errors = [str(record.exc_info[1]).lower() for record in caplog.records if record.exc_info]
    assert any("settings" in error for error in errors)
    assert any("parameter" in error for error in errors)


@pytest.mark.parametrize("operation", [2, 4, 5])
def test_large_accepted_templates_are_rejected_before_registration_or_output(
    running_bridge, print_device, pdf_document, operation
):
    _, gdi, _, _ = print_device
    ranges = tuple(
        ("page-ranges" if index == 0 else "", struct.pack("!ii", 2 * index + 1, 2 * index + 1), 0x33)
        for index in range(500)
    )
    with running_bridge(limits=ResourceLimits(max_job_metadata_bytes=4096)) as address:
        header, _ = response_groups(
            _post(
                address,
                packet(operation, job_attributes=ranges, document=pdf_document if operation == 2 else b""),
            )
        )
        assert header[2] == 0x0408 and not gdi.jobs
        _, history = response_groups(_post(address, packet(10)))
        assert 2 not in history
        if operation != 4:
            assert _submit(address, pdf_document)[0][2] == 0


def override_attributes(*members):
    return (("overrides", b"", 0x34), *members, ("", b"", 0x37))


PAGES = (("", "pages", 0x4A), ("", struct.pack("!ii", 1, 1), 0x33))
COLOR = (("", "print-color-mode", 0x4A), ("", "monochrome", 0x44))


@pytest.mark.parametrize(
    "attributes,status",
    [
        ((("page-ranges", "all", 0x44),), 0x0400),
        (
            (("page-ranges", struct.pack("!ii", 1, 2), 0x33), ("", struct.pack("!ii", 2, 3), 0x33)),
            0x0400,
        ),
        ((("overrides", "not-a-collection", 0x44),), 0x040B),
        (override_attributes(), 0x0400),
        (override_attributes(*PAGES), 0x0400),
        (override_attributes(*COLOR, *PAGES), 0x0400),
        (
            override_attributes(*PAGES, *COLOR, ("", "document-numbers", 0x4A), ("", struct.pack("!ii", 1, 1), 0x33)),
            0x0400,
        ),
        (override_attributes(*PAGES, ("", "vendor-setting", 0x4A), ("", "invalid", 0x44)), 0x040B),
        (override_attributes(*PAGES, ("", "print-color-mode", 0x4A), ("", "invisible", 0x44)), 0x040B),
        (
            override_attributes(*PAGES, *COLOR) + (("", b"", 0x34), *PAGES, *COLOR, ("", b"", 0x37)),
            0x0400,
        ),
        ((("printer-resolution", "fast", 0x44),), 0x040B),
        ((("printer-resolution", struct.pack("!iiB", 72, 72, 5), 0x32),), 0x040B),
        ((("print-quality", 5, 0x23),), 0x040B),
        ((("finishings", 4, 0x23),), 0x040B),
        ((("media-col", "not-a-collection", 0x44),), 0x040B),
        ((("media-col", b"", 0x34), ("", b"", 0x37)), 0x040B),
        (
            (("media-col", b"", 0x34), ("", "media-source", 0x4A), ("", "nonexistent-tray", 0x44), ("", b"", 0x37)),
            0x040B,
        ),
        (
            (("media-col", b"", 0x34), ("", "media-type", 0x4A), ("", "nonexistent-paper", 0x44), ("", b"", 0x37)),
            0x040B,
        ),
        (
            media_collection(21000, 29700) + (("", b"", 0x34), *media_collection(21000, 29700)[1:]),
            0x040B,
        ),
        (
            override_attributes(*PAGES, ("", "document-numbers", 0x4A), ("", struct.pack("!ii", 1, 1), 0x33), *COLOR)
            + (
                ("", b"", 0x34),
                *PAGES,
                ("", "document-numbers", 0x4A),
                ("", struct.pack("!ii", 1, 1), 0x33),
                *COLOR,
                ("", b"", 0x37),
            ),
            0x0400,
        ),
    ],
)
def test_invalid_document_selectors_and_collections_do_not_create_output(
    running_bridge, print_device, pdf_document, caplog, attributes, status
):
    _, gdi, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(
            _post(
                address,
                packet(
                    2,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=attributes,
                    document=pdf_document,
                ),
            )
        )
        assert header[2] == status and not gdi.jobs
        if status == 0x0400:
            rejected = [message for record in caplog.records if "rejected" in (message := record.getMessage().lower())]
            assert any("page" in message or "override" in message for message in rejected)


@pytest.mark.parametrize("document_number,monochrome", [(1, True), (2, False)])
def test_page_overrides_only_affect_the_selected_document(running_bridge, print_device, document_number, monochrome):
    _, gdi, _, _ = print_device
    with pymupdf.open() as document:
        page = document.new_page(width=72, height=72)
        page.draw_rect(page.rect, color=(1, 0, 0), fill=(1, 0, 0))
        data = document.tobytes()
    overrides = override_attributes(
        *PAGES,
        *(
            (("", "document-numbers", 0x4A), ("", struct.pack("!ii", document_number, document_number), 0x33))
            if document_number != 1
            else ()
        ),
        *COLOR,
    )
    with running_bridge() as address:
        header, _ = _submit(address, data, job_attributes=(("print-color-mode", "color", 0x44), *overrides))
        assert header[2] == 0
        red, green, blue = gdi.jobs[0].page_colors[0]
        if monochrome:
            assert red == green == blue and 60 <= red <= 90
        else:
            assert (red, green, blue) == (255, 0, 0)
