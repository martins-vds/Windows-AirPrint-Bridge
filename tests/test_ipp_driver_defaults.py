"""IPP choices override conflicting Windows queue defaults without multiplying copies."""

from pathlib import Path

import pytest

from tests.test_ipp_conformance import _submit
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("color", [False, True])
def test_ipp_defaults_and_client_copies_override_native_monochrome_multiple_copy_and_duplex_defaults(
    running_bridge, print_device, tmp_path, color
):
    windows, gdi, _, _ = print_device
    windows.color = int(color)
    windows.printers["Canon"].Color = 1
    windows.printers["Canon"].Copies = 3
    windows.printers["Canon"].Duplex = 2
    with running_bridge() as address:
        document = Path(make_pdf(tmp_path / "color.pdf")).read_bytes()
        header, _ = _submit(address, document, job_attributes=(("copies", 2, 0x21),))
        assert header[2] == 0
    assert len(gdi.jobs[0].page_colors) == 2
    assert gdi.jobs[0].sheets == 2
    red, green, blue = gdi.jobs[0].page_colors[0]
    assert (red > green == blue) if color else (red == green == blue)
