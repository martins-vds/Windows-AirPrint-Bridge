"""Validate serialized capability declarations as an IPP client would."""

import socket

import pytest

import airprint_bridge as bridge
from tests.ipp_wire import response_groups


def _media_collection(width, height):
    return {
        "media-size": (0x34, {"x-dimension": (0x21, width), "y-dimension": (0x21, height)}),
        "media-bottom-margin": (0x21, 423),
        "media-left-margin": (0x21, 423),
        "media-right-margin": (0x21, 423),
        "media-top-margin": (0x21, 423),
        "media-source": (0x44, "main"),
        "media-type": (0x44, "stationery"),
    }


@pytest.mark.parametrize("color", [False, True])
@pytest.mark.parametrize(
    "paper,default,dimensions", [(9, "iso_a4_210x297mm", (21000, 29700)), (1, "na_letter_8.5x11in", (21590, 27940))]
)
def test_airprint_and_driverless_capability_profile(
    printer_system, monkeypatch, caplog, color, paper, default, dimensions
):
    spooler, _, _ = printer_system
    spooler.color = int(color)
    spooler.printers["Canon"].PaperSize = paper
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    packet = bridge.build_ipp_response(37, 0, bridge._build_printer_attributes("Canon", "192.0.2.10"), 1, 1)
    assert any(default in message and "media" in message.casefold() for message in caplog.messages)
    header, groups = response_groups(packet)
    assert header == (1, 1, 0, 37)
    assert groups[1] == {
        "attributes-charset": (0x47, ["utf-8"]),
        "attributes-natural-language": (0x48, ["en-us"]),
    }
    attrs = groups[4]
    expected = {
        "printer-uri-supported": (0x45, ["ipp://192.0.2.10:631/ipp/print"]),
        "uri-security-supported": (0x44, ["none"]),
        "uri-authentication-supported": (0x44, ["none"]),
        "printer-name": (0x42, ["Canon"]),
        "printer-info": (0x41, ["Canon (workstation)"]),
        "printer-location": (0x41, ["PC: workstation"]),
        "printer-make-and-model": (0x41, ["Canon (workstation)"]),
        "printer-uuid": (0x45, ["urn:uuid:4077850b-e284-5713-8a90-2d85e79c98d1"]),
        "printer-more-info": (0x45, ["http://192.0.2.10:631/"]),
        "ipp-features-supported": (0x44, ["airprint-1.8"]),
        "printer-state": (0x23, [3]),
        "printer-state-reasons": (0x44, ["none"]),
        "document-format-supported": (
            0x49,
            ["application/pdf", "image/urf", "image/jpeg", "image/png", "image/pwg-raster", "application/octet-stream"],
        ),
        "document-format-default": (0x49, ["application/pdf"]),
        "operations-supported": (0x23, [2, 4, 8, 9, 10, 11]),
        "charset-configured": (0x47, ["utf-8"]),
        "charset-supported": (0x47, ["utf-8"]),
        "natural-language-configured": (0x48, ["en-us"]),
        "generated-natural-language-supported": (0x48, ["en-us"]),
        "color-supported": (0x22, [color]),
        "print-color-mode-supported": (0x44, ["monochrome", "color"] if color else ["monochrome"]),
        "print-color-mode-default": (0x44, ["color"] if color else ["monochrome"]),
        "pwg-raster-document-type-supported": (0x44, ["sgray_8", "srgb_8"] if color else ["sgray_8"]),
        "pages-per-minute": (0x21, [10]),
        "media-default": (0x44, [default]),
        "media-ready": (0x44, [default]),
        "media-col-supported": (
            0x44,
            [
                "media-size",
                "media-top-margin",
                "media-left-margin",
                "media-right-margin",
                "media-bottom-margin",
                "media-type",
                "media-source",
            ],
        ),
        "media-source-supported": (0x44, ["main", "auto"]),
        "media-type-supported": (0x44, ["stationery", "auto"]),
        "media-col-default": (0x34, [_media_collection(*dimensions)]),
        "media-col-ready": (0x34, [_media_collection(*dimensions)]),
        "orientation-requested-default": (0x23, [3]),
        "orientation-requested-supported": (0x23, [3, 4, 5, 6]),
        "sides-default": (0x44, ["one-sided"]),
        "sides-supported": (0x44, ["one-sided"]),
        "copies-supported": (0x33, [(1, 99)]),
        "copies-default": (0x21, [1]),
        "ipp-versions-supported": (0x44, ["1.1", "2.0"]),
        "multiple-document-jobs-supported": (0x44, ["false"]),
        "printer-is-accepting-jobs": (0x22, [True]),
        "queued-job-count": (0x21, [0]),
        "pdl-override-supported": (0x44, ["not-attempted"]),
        "compression-supported": (0x44, ["none"]),
        "print-quality-default": (0x23, [4]),
        "print-quality-supported": (0x23, [3, 4, 5]),
        "urf-supported": (
            0x44,
            ["W8", "SRGB24", "V1.4", "RS300-600", "DM1"] if color else ["W8", "V1.4", "RS300-600", "DM1"],
        ),
        "printer-type": (0x21, [5]),
    }
    for side in ("bottom", "left", "right", "top"):
        expected[f"media-{side}-margin-supported"] = 0x21, [423, 0, 635]
    supported = {
        "iso_a4_210x297mm": (21000, 29700),
        "na_letter_8.5x11in": (21590, 27940),
        "iso_a5_148x210mm": (14800, 21000),
        "iso_a6_105x148mm": (10500, 14800),
        "iso_a7_74x105mm": (7400, 10500),
        "iso_a8_52x74mm": (5200, 7400),
        "na_legal_8.5x14in": (21590, 35560),
        "na_index-4x6_4x6in": (10160, 15240),
        "om_small-photo_100x150mm": (10000, 15000),
    }
    media = attrs.pop("media-supported")
    assert media[0] == 0x44
    assert media[1][0] == default
    assert set(media[1]) == set(supported)
    assert len(media[1]) == len(supported), "Duplicate media values"
    size_collections = attrs.pop("media-size-supported")
    database = attrs.pop("media-col-database")
    assert size_collections == (
        0x34,
        [
            {"x-dimension": (0x21, width), "y-dimension": (0x21, height)}
            for width, height in (supported[name] for name in media[1])
        ],
    )
    assert database == (0x34, [_media_collection(*supported[name]) for name in media[1]])
    assert attrs == expected


def test_media_query_failure_returns_complete_a4_profile(printer_system):
    spooler, _, _ = printer_system
    spooler.failures["OpenPrinter"] = OSError("Printer offline")
    _, groups = response_groups(bridge.build_ipp_response(1, 0, bridge._build_printer_attributes("Canon", "192.0.2.1")))
    assert groups[4]["media-default"] == (0x44, ["iso_a4_210x297mm"])
    assert groups[4]["media-col-default"] == (0x34, [_media_collection(21000, 29700)])
