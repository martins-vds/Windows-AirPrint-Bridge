"""Loaded stock is an operator assertion, not a driver capability or default."""

import json

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def describe(address):
    header, groups = response_groups(_post(address, packet(11)))
    assert header[2] == 0
    return groups[4]


@pytest.mark.parametrize("cleared", [None, []])
def test_loaded_stock_changes_without_changing_the_driver_default(running_bridge, print_device, cleared):
    windows, _, _, config = print_device
    windows.forms.append((1, {"x": 2159, "y": 2794}, "Letter"))
    with running_bridge() as address:
        before = describe(address)
        assert before["media-ready"] == before["media-col-ready"] == (0x13, [None])
        config.write_text(
            json.dumps(
                {
                    "printer_media_ready": [
                        {"media": "na_letter_8.5x11in", "media-source": "auto", "media-type": "stationery"}
                    ]
                }
            )
        )
        loaded = describe(address)
        assert loaded["media-default"] == before["media-default"]
        assert loaded["media-ready"] == (0x44, ["na_letter_8.5x11in"])
        stock = loaded["media-col-ready"][1][0]
        assert stock["media-size"] == (
            0x34,
            {"x-dimension": (0x21, 21590), "y-dimension": (0x21, 27940)},
        )
        assert stock["media-source"] == (0x44, "auto")
        assert stock["media-type"] == (0x44, "stationery")
        config.write_text(json.dumps({"printer_media_ready": cleared}))
        removed = describe(address)
        assert removed["media-ready"] == removed["media-col-ready"] == (0x13, [None])


def test_multiple_loaded_media_preserve_collection_members_and_native_stock_type(running_bridge, print_device):
    windows, _, _, config = print_device
    windows.forms.append((1, {"x": 2159, "y": 2794}, "Letter"))
    windows.printers["Canon"].MediaType = 2
    config.write_text(
        json.dumps(
            {
                "printer_media_ready": [
                    {"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "transparency"},
                    {"media": "na_letter_8.5x11in", "media-source": "auto", "media-type": "transparency"},
                ]
            }
        )
    )
    with running_bridge() as address:
        loaded = describe(address)
    assert loaded["media-ready"] == (0x44, ["iso_a4_210x297mm", "na_letter_8.5x11in"])
    tag, stock = loaded["media-col-ready"]
    assert tag == 0x34
    assert [(entry["media-size"], entry["media-source"], entry["media-type"]) for entry in stock] == [
        (
            (0x34, {"x-dimension": (0x21, 21000), "y-dimension": (0x21, 29700)}),
            (0x44, "auto"),
            (0x44, "transparency"),
        ),
        (
            (0x34, {"x-dimension": (0x21, 21590), "y-dimension": (0x21, 27940)}),
            (0x44, "auto"),
            (0x44, "transparency"),
        ),
    ]


@pytest.mark.parametrize(
    "configured",
    [
        "iso_a4_210x297mm",
        [42],
        [{}],
        [{"media": "unknown", "media-source": "auto", "media-type": "stationery"}],
        [{"media": "iso_a4_210x297mm", "media-source": "not-a-tray", "media-type": "stationery"}],
        [{"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "not-a-type"}],
        [{"media": 42, "media-source": "auto", "media-type": "stationery"}],
        [{"media": "iso_a4_210x297mm", "media-source": "auto", "media-type": "stationery"}] * 2,
    ],
)
def test_invalid_loaded_stock_is_reported_instead_of_inventing_ready_paper(
    running_bridge, print_device, caplog, configured
):
    _, device, _, config = print_device
    config.write_text(json.dumps({"printer_media_ready": configured}))
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500
    assert not device.jobs
    assert any(record.exc_info and "printer_media_ready" in str(record.exc_info[1]) for record in caplog.records)
