"""Driver changes must affect the capabilities seen by an IPP client."""

import socket

import pytest

import airprint_bridge as bridge
from tests.ipp_wire import response_groups
from tests.windows_fakes import WindowsError


def _capabilities():
    _, groups = response_groups(
        bridge.build_ipp_response(37, 0, bridge._build_printer_attributes("Canon", "192.0.2.10"))
    )
    return groups[4]


@pytest.mark.parametrize("color", [False, True])
def test_color_capabilities_follow_the_driver_without_promising_color_on_a_monochrome_device(printer_system, color):
    spooler, _, _ = printer_system
    spooler.color = int(color)
    attributes = _capabilities()
    assert attributes["color-supported"] == (0x22, [color])
    assert ("color" in attributes["print-color-mode-supported"][1]) is color
    assert ("SRGB24" in attributes["urf-supported"][1]) is color
    assert ("srgb_8" in attributes["pwg-raster-document-type-supported"][1]) is color
    assert "monochrome" in attributes["print-color-mode-supported"][1]


def test_media_capabilities_change_with_the_forms_the_driver_actually_exposes(printer_system):
    spooler, _, _ = printer_system
    a4 = _capabilities()
    spooler.forms = [(1, {"x": 2159, "y": 2794}, "Letter")]
    spooler.printers["Canon"].PaperSize = 1
    letter = _capabilities()
    assert a4["media-supported"] == (0x44, ["iso_a4_210x297mm"])
    assert letter["media-supported"] == (0x44, ["na_letter_8.5x11in"])
    assert a4["media-default"] != letter["media-default"]
    collection = letter["media-col-default"][1][0]["media-size"][1]
    assert collection["x-dimension"] == (0x21, 21590)
    assert collection["y-dimension"] == (0x21, 27940)


def test_custom_driver_forms_are_advertised_with_their_real_dimensions(printer_system):
    spooler, _, _ = printer_system
    spooler.forms = [(256, {"x": 1000, "y": 500}, "Shipping label")]
    spooler.printers["Canon"].PaperSize = 256
    spooler.printers["Canon"].PaperWidth = 1000
    spooler.printers["Canon"].PaperLength = 500
    attributes = _capabilities()
    assert len(attributes["media-supported"][1]) == 1
    size = attributes["media-size-supported"][1][0]
    assert size["x-dimension"] == (0x21, 10000)
    assert size["y-dimension"] == (0x21, 5000)
    assert attributes["media-default"][1][0] in attributes["media-supported"][1]


def test_default_paper_is_not_misrepresented_as_sensed_loaded_paper(printer_system):
    attributes = _capabilities()
    assert attributes["media-ready"] == (0x13, [None])
    assert attributes["media-col-ready"] == (0x13, [None])


def test_nominal_speeds_follow_the_driver_and_unavailable_rates_remain_unknown(printer_system):
    spooler, _, _ = printer_system
    spooler.print_rates = {1: 17, 2: 8}
    known = _capabilities()
    assert known["pages-per-minute"] == (0x21, [17])
    assert known["pages-per-minute-color"] == (0x21, [8])
    spooler.print_rates = {1: -1, 2: 0}
    unknown = _capabilities()
    assert unknown["pages-per-minute"] == (0x12, [None])
    assert unknown["pages-per-minute-color"] == (0x12, [None])
    spooler.color = 0
    assert "pages-per-minute-color" not in _capabilities()


def test_queue_query_failure_is_not_an_idle_and_ready_printer(printer_system):
    spooler, _, _ = printer_system
    spooler.failures["OpenPrinter"] = WindowsError(1722, "OpenPrinter", "RPC server unavailable")
    with pytest.raises(WindowsError, match="RPC server unavailable"):
        _capabilities()


def test_printer_identity_is_stable_until_its_host_identity_changes(printer_system, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    first = _capabilities()
    repeated = _capabilities()
    monkeypatch.setattr(socket, "gethostname", lambda: "replacement-workstation")
    moved = _capabilities()
    assert first["printer-uuid"] == repeated["printer-uuid"]
    assert first["printer-uuid"] != moved["printer-uuid"]
    assert first["printer-name"] == moved["printer-name"] == (0x42, ["Canon"])
    assert "workstation" in first["printer-info"][1][0]
    assert "replacement-workstation" in moved["printer-info"][1][0]


@pytest.mark.parametrize("character,count,visible", [("\u5370", 60, 42), ("\u00e9", 80, 63)])
def test_long_unicode_queue_labels_remain_valid_ipp_text_without_changing_queue_identity(
    printer_system, character, count, visible
):
    spooler, _, _ = printer_system
    name = character * count
    spooler.printers[name] = spooler.printers["Canon"]
    _, groups = response_groups(bridge.build_ipp_response(37, 0, bridge._build_printer_attributes(name, "192.0.2.10")))
    attributes = groups[4]
    assert attributes["printer-name"] == (0x42, [character * visible])
    assert attributes["printer-info"][1][0] == character * visible
    assert attributes["printer-uuid"] != _capabilities()["printer-uuid"]
    assert attributes["printer-make-and-model"] == _capabilities()["printer-make-and-model"]
