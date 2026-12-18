"""Advertised fallbacks and their diagnostics describe the actual native mode."""

import pytest
import win32con
import win32print

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_unidentified_default_resolution_uses_the_announced_fallback_for_imageable_margins(
    running_bridge, print_device, caplog
):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].PrintQuality = -4
    windows.printers["Canon"].YResolution = 0
    windows.resolutions = ((300, 600), (600, 600))
    gdi.dpi = (600, 600)
    gdi.margins_by_paper[9] = (30, 120, 60, 180)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        attributes = groups[4]
        assert attributes["printer-resolution-default"] == (0x32, [(300, 600, 3)])
        stock = attributes["media-col-default"][1][0]
        assert stock["media-left-margin"] == (0x21, 254)
        assert stock["media-right-margin"] == (0x21, 508)
        assert stock["media-top-margin"] == (0x21, 508)
        assert stock["media-bottom-margin"] == (0x21, 762)
        assert any(
            record.levelname == "WARNING"
            and "resolution" in record.getMessage().lower()
            and "(300, 600)" in record.getMessage()
            for record in caplog.records
        )


@pytest.mark.parametrize("rate", [0, 1])
def test_unreported_rates_remain_unknown_but_a_one_page_per_minute_device_is_advertised(
    running_bridge, print_device, caplog, rate
):
    windows, _, _, _ = print_device
    windows.print_rates = {1: rate, 2: rate}
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        for name in ("pages-per-minute", "pages-per-minute-color"):
            assert groups[4][name] == ((0x21, [1]) if rate else (0x12, [None]))
        if not rate:
            for mode in (1, 2):
                assert any(
                    record.levelname == "INFO"
                    and "nominal print rate" in record.getMessage().lower()
                    and f"color mode {mode}" in record.getMessage().lower()
                    for record in caplog.records
                )


def test_a_driver_without_a_default_devmode_reports_why_its_nominal_speed_is_unknown(
    running_bridge, print_device, monkeypatch, caplog
):
    windows, _, _, _ = print_device
    get_printer = windows.GetPrinter

    def without_mode(handle, level):
        return {**get_printer(handle, level), "pDevMode": None}

    monkeypatch.setattr(win32print, "GetPrinter", without_mode)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        assert groups[4]["pages-per-minute"] == (0x12, [None])
        assert any(
            record.levelname == "INFO"
            and "default mode" in record.getMessage().lower()
            and "nominal print rate" in record.getMessage().lower()
            for record in caplog.records
        )


def test_inconsistent_native_paper_inventories_do_not_advertise_a_truncated_inventory(
    running_bridge, print_device, monkeypatch, caplog
):
    windows, _, _, _ = print_device
    capabilities = windows.DeviceCapabilities

    def inconsistent_sizes(printer, port, capability, *mode):
        result = capabilities(printer, port, capability, *mode)
        return (*result, {"x": 1016, "y": 1524}) if capability == win32con.DC_PAPERSIZE else result

    monkeypatch.setattr(win32print, "DeviceCapabilities", inconsistent_sizes)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500 and 4 not in groups
        assert any(record.exc_info and isinstance(record.exc_info[1], ValueError) for record in caplog.records)


def test_missing_resolution_inventory_retains_the_native_capability_in_the_error(running_bridge, print_device, caplog):
    windows, _, _, _ = print_device
    windows.resolutions = ()
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500
        assert any(
            record.exc_info
            and isinstance(record.exc_info[1], OSError)
            and "no resolutions" in str(record.exc_info[1]).lower()
            for record in caplog.records
        )


def test_a_monochrome_device_uses_monochrome_defaults_for_unqualified_print_jobs(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.color = 0
    windows.print_rates = {1: 10, 2: -1}
    with running_bridge() as address:
        _, attributes = response_groups(_post(address, packet(11)))
        assert attributes[4]["print-color-mode-default"] == (0x44, ["monochrome"])
        header, groups = response_groups(_post(address, packet(2, document=pdf_document)))
        assert header[2] == 0
        identifier = groups[2]["job-id"][1][0]
        _, job = response_groups(_post(address, packet(9, operation_attributes=(("job-id", identifier, 0x21),))))
        assert job[2]["print-color-mode"] == (0x44, ["monochrome"])
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1
