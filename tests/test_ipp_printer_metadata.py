"""Printer descriptions must remain truthful and usable as the native queue changes."""

import http.client
import io
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

import pytest
from PIL import Image

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_ipp_multi_operation_jobs import create
from tests.test_printing_behavior import print_device as print_device


def test_configured_descriptions_and_nominal_rates_are_reported_without_claiming_ready_stock(
    running_bridge, print_device, caplog
):
    windows, _, _, config = print_device
    windows.print_rates = {1: 0, 2: -1}
    config.write_text(
        json.dumps(
            {
                "printer_organization": "Print Lab",
                "printer_organizational_unit": "Test Room",
                "printer_geo_location": "geo:12.5,-45.25;u=100",
                "pages_per_minute": 12,
                "pages_per_minute_color": 3,
            }
        )
    )
    with running_bridge() as address:
        _, response = response_groups(_post(address, packet(11)))
        attributes = response[4]
        assert attributes["printer-organization"] == (0x41, ["Print Lab"])
        assert attributes["printer-organizational-unit"] == (0x41, ["Test Room"])
        assert attributes["printer-geo-location"] == (0x45, ["geo:12.5,-45.25;u=100"])
        assert attributes["pages-per-minute"] == (0x21, [12])
        assert attributes["pages-per-minute-color"] == (0x21, [3])
        assert attributes["media-ready"] == (0x13, [None])
        icon_tag, icons = attributes["printer-icons"]
        assert icon_tag == 0x45
        icon = urlsplit(icons[0])
        assert icon.hostname == address[0] and icon.port == address[1]
        connection = http.client.HTTPConnection(icon.hostname, icon.port, timeout=3)
        try:
            connection.request("GET", icon.path)
            resource = connection.getresponse()
            assert resource.status == 200 and resource.getheader("Content-Type") == "image/png"
            with Image.open(io.BytesIO(resource.read())) as image:
                assert image.width >= 128 and image.height >= 128 and image.mode == "RGBA"
                assert image.getbbox() is not None
        finally:
            connection.close()
    assert any(
        record.levelname == "WARNING"
        and "rate" in record.getMessage().lower()
        and "Canon" in record.getMessage()
        and "2" in record.getMessage()
        and record.exc_info
        and record.exc_info[2] is not None
        for record in caplog.records
    )


@pytest.mark.parametrize("location", ["geo:90,180", "geo:-90,-180"])
def test_valid_metadata_boundaries_are_usable_without_truncating_utf8_or_overflowing_ipp(
    running_bridge, print_device, location
):
    _, _, _, config = print_device
    organization = "\u00e9" * 63 + "!"
    config.write_text(
        json.dumps(
            {
                "printer_organization": organization,
                "printer_geo_location": location,
                "pages_per_minute": 0,
                "pages_per_minute_color": 2147483647,
            }
        )
    )
    with running_bridge() as address:
        header, response = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        assert response[4]["printer-organization"] == (0x41, [organization])
        assert response[4]["printer-geo-location"] == (0x45, [location])
        assert response[4]["pages-per-minute"] == (0x21, [0])
        assert response[4]["pages-per-minute-color"] == (0x21, [2147483647])


def test_printer_change_times_track_observed_changes_and_survive_registry_restart(running_bridge, print_device):
    windows, _, _, config = print_device
    clock = [1000.0]
    with running_bridge(clock=lambda: clock[0]) as address:
        _, first = response_groups(_post(address, packet(11)))
        assert first[4]["printer-config-change-time"] == first[4]["printer-state-change-time"] == (0x21, [0])
        assert first[4]["printer-current-time"] == (0x31, [datetime.fromtimestamp(1000, timezone.utc)])
        assert first[4]["printer-alert"] == (0x30, [b""])
        assert first[4]["printer-alert-description"] == (0x41, [""])
        assert first[4]["printer-geo-location"] == (0x12, [None])
        clock[0] += 10
        windows.status = 1 | 0x10  # PRINTER_STATUS_PAUSED | PRINTER_STATUS_PAPER_OUT
        _, paused = response_groups(_post(address, packet(11)))
        assert paused[4]["printer-state"] == (0x23, [5])
        assert paused[4]["printer-state-change-time"] == (0x21, [10])
        assert paused[4]["printer-state-change-date-time"] == (0x31, [datetime.fromtimestamp(1010, timezone.utc)])
        assert paused[4]["printer-config-change-time"] == first[4]["printer-config-change-time"]
        assert paused[4]["printer-alert"] == (0x30, [b"code=other"])
        for field in ("printer-state-message", "printer-alert-description"):
            tag, messages = paused[4][field]
            assert tag == 0x41
            assert "paused" in messages[0] and "media-empty-error" in messages[0]
        clock[0] += 10
        config.write_text(json.dumps({"printer_organization": "Print Lab"}))
        _, configured = response_groups(_post(address, packet(11)))
        assert configured[4]["printer-config-change-time"] == (0x21, [20])
        assert configured[4]["printer-config-change-date-time"] == (0x31, [datetime.fromtimestamp(1020, timezone.utc)])
        assert configured[4]["printer-state-change-time"] == paused[4]["printer-state-change-time"]
        port = address[1]
    clock[0] += 10
    with running_bridge(clock=lambda: clock[0], port=port) as address:
        _, restarted = response_groups(_post(address, packet(11)))
        assert restarted[4]["printer-config-change-date-time"] == configured[4]["printer-config-change-date-time"]
        assert restarted[4]["printer-state-change-date-time"] == paused[4]["printer-state-change-date-time"]
        assert restarted[4]["printer-up-time"] == (0x21, [30])
        windows.status = 0
        _, recovered = response_groups(_post(address, packet(11)))
        assert recovered[4]["printer-state"] == (0x23, [3])
        assert recovered[4]["printer-alert"] == (0x30, [b""])
        assert recovered[4]["printer-alert-description"] == (0x41, [""])


def test_clock_jumps_do_not_overflow_the_printers_ipp_integer_timestamps(running_bridge, print_device):
    windows, _, _, config = print_device
    clock = [1000.0]
    with running_bridge(clock=lambda: clock[0]) as address:
        assert response_groups(_post(address, packet(11)))[0][2] == 0
        clock[0] += 2147483747
        windows.status = 1
        config.write_text(json.dumps({"printer_organization": "Reconfigured"}))
        header, response = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        for name in ("printer-up-time", "printer-config-change-time", "printer-state-change-time"):
            assert response[4][name] == (0x21, [2147483647])
        assert response[4]["printer-current-time"] == (0x31, [datetime.fromtimestamp(clock[0], timezone.utc)])


def test_job_and_printer_uptimes_are_the_same_nonzero_clock_across_restart(running_bridge, tmp_path):
    clock = [1000.0]
    database = tmp_path / "uptime.sqlite3"
    with running_bridge(path=database, clock=lambda: clock[0]) as address:
        identifier = create(address)
        _, printer = response_groups(_post(address, packet(11)))
        _, job = response_groups(_post(address, packet(9, operation_attributes=(("job-id", identifier, 0x21),))))
        assert job[2]["job-printer-up-time"] == printer[4]["printer-up-time"] == (0x21, [1])
    clock[0] += 15
    with running_bridge(path=database, clock=lambda: clock[0]) as address:
        _, printer = response_groups(_post(address, packet(11)))
        _, job = response_groups(_post(address, packet(9, operation_attributes=(("job-id", identifier, 0x21),))))
        assert job[2]["job-printer-up-time"] == printer[4]["printer-up-time"] == (0x21, [15])


@pytest.mark.parametrize(
    "values",
    [
        {"printer_geo_location": "not-a-geo-uri"},
        {"printer_geo_location": "geo:91,0"},
        {"printer_geo_location": "geo:0,-181"},
        {"printer_organization": "x" * 128},
        {"printer_organizational_unit": 12},
        {"pages_per_minute": -1},
        {"pages_per_minute": 2**31},
        {"pages_per_minute": True},
        {"pages_per_minute_color": "fast"},
    ],
)
def test_invalid_configured_descriptions_fail_without_advertising_fabricated_values(
    running_bridge, print_device, caplog, values
):
    _, _, _, config = print_device
    config.write_text(json.dumps(values))
    with running_bridge() as address:
        header, response = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500 and 4 not in response
        assert "failed" in caplog.text
        key = next(iter(values))
        errors = [str(record.exc_info[1]).lower() for record in caplog.records if record.exc_info]
        assert any(key in error or key.replace("_", "-") in error for error in errors)


@pytest.mark.parametrize(
    "capability,value,diagnostic",
    [
        ("resolutions", ((0, 72),), "invalid printer resolutions"),
        ("bins", (), "no bin"),
        ("media_types", (), "no type"),
    ],
)
def test_invalid_native_capabilities_fail_without_advertising_a_fabricated_default(
    running_bridge, print_device, caplog, capability, value, diagnostic
):
    windows, _, _, _ = print_device
    setattr(windows, capability, value)
    with running_bridge() as address:
        header, response = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500 and 4 not in response
        assert diagnostic in caplog.text.lower()
