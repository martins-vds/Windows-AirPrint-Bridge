"""Client selection and display workflows consume the advertised wire contracts."""

import http.client
import re
import socket
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import pymupdf
import pytest

from airprint.discovery import MDNSAdvertiser
from tests.discovery_fakes import Discovery
from tests.ipp_wire import response_groups
from tests.test_ipp_client_negotiation import Client
from tests.test_ipp_conformance import media_collection
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device
from tests.test_raster_behavior import raster_file


def test_a_client_can_display_the_discovered_printer_and_open_its_information_page(running_bridge, monkeypatch, caplog):
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    discovery = Discovery()
    advertiser = MDNSAdvertiser("Canon", "127.0.0.1", zeroconf_factory=discovery)
    advertiser.register()
    try:
        with running_bridge() as address:
            client = Client(address)
            model = client.values("printer-make-and-model", 0x41)[0]
            location = client.values("printer-location", 0x41)[0]
            identifier = UUID(client.values("printer-uuid", 0x45)[0].removeprefix("urn:uuid:"))
            assert "Windows AirPrint Bridge" in model
            assert "Canon" in client.values("printer-info", 0x41)[0]
            assert "workstation" in location
            assert all(UUID(info.properties[b"UUID"].decode()) == identifier for info in discovery.services)
            for info in discovery.services:
                assert any(
                    info.type in record.getMessage() and "register" in record.getMessage().casefold()
                    for record in caplog.records
                )
            for name, tag in (
                ("charset-configured", 0x47),
                ("charset-supported", 0x47),
                ("natural-language-configured", 0x48),
                ("generated-natural-language-supported", 0x48),
            ):
                assert all(re.fullmatch(r"[a-z][a-z0-9-]*", value) for value in client.values(name, tag))
            assert client.values("pdl-override-supported", 0x44)[0] in {"attempted", "not-attempted"}
            information = urlsplit(client.values("printer-more-info", 0x45)[0])
            assert information.scheme == "http" and information.hostname == address[0]
            connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
            try:
                connection.request("GET", information.path)
                response = connection.getresponse()
                assert response.status == 200
                assert "Canon" in response.read().decode("utf-8")
            finally:
                connection.close()
    finally:
        advertiser.unregister()
    assert not discovery.services


@pytest.mark.parametrize("color", [False, True])
def test_a_grayscale_only_raster_client_can_find_a_compatible_encoding_and_print(running_bridge, print_device, color):
    windows, gdi, _, _ = print_device
    windows.color = int(color)
    with running_bridge() as address:
        client = Client(address)
        encoders = {"sgray_8": lambda: raster_file("PWG", bits=8, color_space=18, body=b"\x1f\x1f\x00")}
        selected = next(
            value for value in client.values("pwg-raster-document-type-supported", 0x44) if value in encoders
        )
        header, _ = response_groups(
            client.send(
                2,
                operation_attributes=(("document-format", "image/pwg-raster", 0x49),),
                job_attributes=(("print-color-mode", "monochrome", 0x44),),
                document=encoders[selected](),
            )
        )
        assert header[2] == 0
    assert gdi.jobs[0].state == "queued"
    assert gdi.jobs[0].page_colors[0] == (0, 0, 0)


@pytest.mark.parametrize(
    "orientation,expected_size,first_color",
    [(4, (842, 595), "blue"), (5, (842, 595), "red"), (6, (595, 842), "blue")],
)
def test_requested_landscape_and_reverse_options_are_offered_and_rotate_the_printed_content(
    running_bridge, print_device, orientation, expected_size, first_color
):
    _, gdi, _, _ = print_device
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        page.draw_rect((0, 0, 595, 421), color=None, fill=(1, 0, 0))
        page.draw_rect((0, 421, 595, 842), color=None, fill=(0, 0, 1))
        data = document.tobytes()
    with running_bridge() as address:
        client = Client(address)
        selected = next(
            value for value in client.values("orientation-requested-supported", 0x23) if value == orientation
        )
        header, _ = response_groups(
            client.send(
                2,
                operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                job_attributes=(("orientation-requested", selected, 0x23),),
                document=data,
            )
        )
        assert header[2] == 0
    page = gdi.jobs[0].last_page
    assert page.size == expected_size
    if orientation in (4, 5):
        samples = (
            page.getpixel((page.width // 4, page.height // 2)),
            page.getpixel((3 * page.width // 4, page.height // 2)),
        )
    else:
        samples = (
            page.getpixel((page.width // 2, page.height // 4)),
            page.getpixel((page.width // 2, 3 * page.height // 4)),
        )
    assert samples == (((0, 0, 255), (255, 0, 0)) if first_color == "blue" else ((255, 0, 0), (0, 0, 255)))


def test_a_client_can_select_a_nondefault_photo_size_from_the_supported_size_collection(
    running_bridge, print_device, tmp_path
):
    windows, gdi, _, _ = print_device
    windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
    document = Path(make_pdf(tmp_path / "photo.pdf")).read_bytes()
    with running_bridge() as address:
        client = Client(address)
        size = next(
            value
            for value in client.values("media-size-supported", 0x34)
            if (value["x-dimension"][1], value["y-dimension"][1]) == (10000, 15000)
        )
        header, _ = response_groups(
            client.send(
                2,
                operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                job_attributes=media_collection(size["x-dimension"][1], size["y-dimension"][1]),
                document=document,
            )
        )
        assert header[2] == 0
    assert gdi.jobs[0].last_page.size == (283, 425)
