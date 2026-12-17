"""Printer selection and capability queries through realistic Win32 substitutes."""

import pytest

import airprint_bridge as bridge
from airprint import printers
from tests.windows_fakes import driver_mode


@pytest.mark.parametrize(
    "installed,configured,user,default_w,default_a,expected",
    [
        (["Canon", "Other"], " cAnOn ", "Other", "Other", None, "Canon"),
        ([], " Network Printer ", None, None, None, "Network Printer"),
        (["Canon", "Other"], "Deleted", "Other", "Canon", None, "Other"),
        (["Microsoft Print to PDF", "Canon"], "", "Microsoft Print to PDF", None, None, "Canon"),
        (["Canon", "Other"], "", "Deleted", "other", None, "Other"),
        (["Canon", "Other"], "", None, None, "Other", "Other"),
        (["Microsoft Print to PDF", "FAX"], "", None, "fax", None, "FAX"),
        (["Microsoft Print to PDF"], "", None, "Deleted", None, "Microsoft Print to PDF"),
        ([], "", "Disconnected", "Other", None, "Disconnected"),
        ([], "", None, "Network", None, "Network"),
        ([], "", None, None, None, ""),
    ],
)
def test_target_printer_priority(printer_system, caplog, installed, configured, user, default_w, default_a, expected):
    import json

    spooler, registry, config = printer_system
    spooler.printers = {name: driver_mode() for name in installed}
    spooler.default_w, spooler.default_a = default_w, default_a
    config.write_text(json.dumps({"printer_name": configured}))
    if user:
        registry.profiles["S-1-5-21-100"] = user + ",winspool,Ne00:"
    assert bridge.get_default_printer() == expected
    requested = configured.strip()
    if requested and requested.casefold() not in {name.casefold() for name in installed}:
        assert any(
            requested in message and all(name in message for name in installed)
            for message in (record.getMessage() for record in caplog.records if record.levelname == "WARNING")
        )
    if not requested:
        assert any(
            "installed" in message.casefold()
            and expected in message
            and all(name in message for name in installed)
            and "None" not in message
            for message in caplog.messages
        )


def test_service_reads_only_interactive_profiles_and_skips_missing_device_values(printer_system):
    spooler, registry, _ = printer_system
    registry.profiles = {
        ".DEFAULT": "Wrong,winspool,Ne00:",
        "S-1-5-18": "Wrong,winspool,Ne00:",
        "S-1-5-21-100_Classes": "Wrong,winspool,Ne00:",
        "S-1-5-21-100": FileNotFoundError("No Device value"),
        "S-1-5-21-101": 123,
        "S-1-5-21-102": " ,winspool,Ne00:",
        "S-1-5-21-103": "Canon,winspool,Ne00:",
        "S-1-5-21-104": "Canon,winspool,Ne00:",
    }
    assert bridge.get_default_printer() == "Canon"
    assert set(registry.visited) == {f"S-1-5-21-{number}" for number in range(100, 105)}


def test_unavailable_printer_enumeration_uses_current_context_and_logs(printer_system, caplog):
    spooler, _, _ = printer_system
    spooler.failures["EnumPrinters"] = OSError("Spooler unavailable")
    spooler.failures["GetDefaultPrinterW"] = OSError("No wide default")
    spooler.default_a = "Network"
    assert bridge.get_default_printer() == "Network"
    assert "enumprinters failed" in caplog.text.casefold()
    assert "default printer lookup failed" in caplog.text.casefold()
    causes = {str(record.exc_info[1]) for record in caplog.records if record.exc_info}
    assert {"Spooler unavailable", "No wide default"} <= causes


def test_missing_optional_default_getter_does_not_prevent_selection(printer_system, monkeypatch):
    import win32print

    monkeypatch.delattr(win32print, "GetDefaultPrinterW")
    assert bridge.get_default_printer() == "Canon"


def test_network_connections_are_eligible_physical_printers(printer_system):
    spooler, _, _ = printer_system
    name = r"\\print-server\Canon"
    spooler.printers = {name: driver_mode()}
    spooler.connections.add(name)
    assert bridge.get_default_printer() == name


def test_color_support_works_when_optional_constant_tables_are_incomplete(printer_system, monkeypatch):
    import win32con

    spooler, _, _ = printer_system
    monkeypatch.delattr(win32con, "DC_COLORDEVICE")
    spooler.color = 0
    assert bridge.is_color_printer("Canon") is False


def test_a_queue_disappearing_during_a_color_query_keeps_the_unknown_color_fallback(printer_system, caplog):
    spooler, _, _ = printer_system
    spooler.failures["DeviceCapabilities"] = OSError("Printer busy")
    spooler.failures["OpenPrinter"] = OSError("Queue removed")
    caplog.set_level("DEBUG")
    assert bridge.is_color_printer("Canon") is True
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    assert "Canon" in errors[0].getMessage()
    assert "devmode" in errors[0].getMessage().casefold()
    assert errors[0].exc_info is not None and str(errors[0].exc_info[1]) == "Queue removed"


def test_unknown_driver_media_falls_back_to_a4_and_closes_the_printer(printer_system):
    spooler, _, _ = printer_system
    spooler.failures["DocumentProperties"] = OSError("Driver query failed")
    spooler.failures["GetPrinter"] = OSError("Printer properties unavailable")
    assert printers.get_default_media("Canon") == "iso_a4_210x297mm"


@pytest.mark.parametrize(
    "capability,color,fields,expected",
    [(1, 1, 0x800, True), (0, 2, 0x800, False), (-1, 1, 0x800, False), (-1, 2, 0x800, True), (-1, 1, 0, True)],
)
def test_color_support_uses_capabilities_then_flagged_devmode(
    printer_system, caplog, capability, color, fields, expected
):
    spooler, _, _ = printer_system
    spooler.color = capability
    spooler.printers["Canon"].Color = color
    spooler.printers["Canon"].Fields = fields
    assert bridge.is_color_printer("Canon") is expected
    if capability >= 0:
        assert any(
            "Canon" in message and "dc_colordevice" in message.casefold() and str(bool(capability)) in message
            for message in caplog.messages
        )


@pytest.mark.parametrize("failure", ["DocumentProperties", "initialize_devmode"])
def test_devmode_query_falls_back_to_level_two_properties(printer_system, caplog, failure):
    spooler, _, _ = printer_system
    spooler.color = -1
    spooler.printers["Canon"].Color = 1
    spooler.failures[failure] = OSError("Driver query failed")
    assert bridge.is_color_printer("Canon") is False
    assert any("documentproperties" in message.casefold() and "Canon" in message for message in caplog.messages)


@pytest.mark.parametrize("size,result", [(0, 1), (-1, 1), (224, -1)])
def test_devmode_query_rejects_unsuccessful_driver_results(printer_system, size, result):
    spooler, _, _ = printer_system
    spooler.color = -1
    spooler.size_result, spooler.output_result = size, result
    spooler.printers["Canon"].Color = 1
    assert bridge.is_color_printer("Canon") is False


def test_unavailable_capability_and_devmode_queries_keep_color_fallback_visible(printer_system, caplog):
    spooler, _, _ = printer_system
    for operation in ("DeviceCapabilities", "DocumentProperties", "GetPrinter"):
        spooler.failures[operation] = OSError("Unavailable")
    assert bridge.is_color_printer("Canon") is True
    assert "getprinter failed" in caplog.text.casefold()
    for operation in ("DeviceCapabilities", "DocumentProperties", "GetPrinter"):
        assert any(operation.casefold() in message.casefold() and "Canon" in message for message in caplog.messages)
    assert any(
        record.exc_info and str(record.exc_info[1]) == "Unavailable" and "getprinter" in record.getMessage().casefold()
        for record in caplog.records
    )


def test_removed_queue_media_fallback_reports_its_cause(printer_system, caplog):
    spooler, _, _ = printer_system
    spooler.failures["OpenPrinter"] = OSError("Queue removed")
    assert printers.get_default_media("Canon") == "iso_a4_210x297mm"
    assert any(
        record.exc_info and str(record.exc_info[1]) == "Queue removed" and "media" in record.getMessage().casefold()
        for record in caplog.records
    )


def test_initialized_driver_values_work_when_level_two_properties_are_unavailable(printer_system):
    spooler, _, _ = printer_system
    spooler.failures["GetPrinter"] = OSError("Level-two properties unavailable")
    spooler.color = -1
    spooler.printers["Canon"].Color = 1
    spooler.printers["Canon"].PaperSize = 1
    assert bridge.is_color_printer("Canon") is False
    assert printers.get_default_media("Canon") == "na_letter_8.5x11in"


@pytest.mark.parametrize(
    "paper,width,length,expected",
    [
        (9, 0, 0, "iso_a4_210x297mm"),
        (8, 0, 0, "iso_a3_297x420mm"),
        (11, 0, 0, "iso_a5_148x210mm"),
        (70, 0, 0, "iso_a6_105x148mm"),
        (1, 0, 0, "na_letter_8.5x11in"),
        (5, 0, 0, "na_legal_8.5x14in"),
        (256, 1500, 1000, "na_index-4x6_4x6in"),
        (256, 0, 1000, "iso_a4_210x297mm"),
        (256, 123, 456, "iso_a4_210x297mm"),
        (256, 740, 1079, "iso_a7_74x105mm"),
        (256, 740, 1080, "iso_a4_210x297mm"),
    ],
)
def test_active_media_matches_standard_or_custom_printer_forms(printer_system, caplog, paper, width, length, expected):
    spooler, _, _ = printer_system
    mode = spooler.printers["Canon"]
    mode.PaperSize, mode.PaperWidth, mode.PaperLength = paper, width, length
    assert printers.get_default_media("Canon") == expected
    assert not any(record.exc_info for record in caplog.records)
