"""Negotiated stock and normal quality remain observable in completed job history."""

import struct

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import media_collection, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_nondefault_collection_stock_and_normal_quality_are_retained_with_the_actual_output(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.forms.append((257, {"x": 1160, "y": 1680}, "Custom photo"))
    with running_bridge() as address:
        header, created = response_groups(
            _post(
                address,
                packet(
                    2,
                    job_attributes=(
                        *media_collection(11600, 16800),
                        ("printer-resolution", struct.pack("!iiB", 144, 144, 3), 0x32),
                        ("print-quality", 4, 0x23),
                    ),
                    document=pdf_document,
                ),
            )
        )
        assert header[2] == 0
        identifier = created[2]["job-id"][1][0]
        _, history = response_groups(_post(address, packet(9, operation_attributes=(("job-id", identifier, 0x21),))))
        job = history[2]
        assert job["media"] == (0x44, ["custom_win32_116x168mm"])
        assert job["media-col"][1][0]["media-size"][1] == {
            "x-dimension": (0x21, 11600),
            "y-dimension": (0x21, 16800),
        }
        assert job["printer-resolution"] == (0x32, [(72, 72, 3)])
        assert job["print-quality"] == (0x23, [4])
        assert gdi.jobs[0].last_page.size == (329, 476)
        native = windows.jobs[gdi.jobs[0].identifier]["pDevMode"]
        assert (native.PrintQuality, native.YResolution) == (72, 72)
