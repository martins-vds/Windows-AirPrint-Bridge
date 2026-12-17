"""Image ingestion limits exercised through real decoders and HTTP submissions."""

import io
import json

import pytest
from PIL import Image

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("encoding,mime", [("PNG", "image/png"), ("JPEG", "image/jpeg")])
@pytest.mark.parametrize("within_budget", [False, True])
def test_decoded_image_budget_rejects_before_native_spooling_but_accepts_the_exact_rgb_boundary(
    running_bridge, print_device, encoding, mime, within_budget, caplog
):
    windows, gdi, _, config = print_device
    encoded = io.BytesIO()
    with Image.new("RGB", (1024, 512), "red") as image:
        image.save(encoded, encoding)
    maximum = 1024 * 512 * 3 - (0 if within_budget else 1)
    config.write_text(json.dumps({"max_raster_bytes": maximum}), encoding="utf-8")
    limits = ResourceLimits(max_raster_bytes=maximum)
    with running_bridge(limits=limits) as address:
        header, _ = response_groups(
            _post(
                address,
                packet(2, operation_attributes=(("document-format", mime, 0x49),), document=encoded.getvalue()),
            )
        )
        if within_budget:
            assert header[2] == 0
            assert gdi.jobs[0].state == "queued"
        else:
            assert header[2] == 0x0408
            assert not windows.jobs
            assert not gdi.jobs
            assert any("decoded image" in record.getMessage().lower() for record in caplog.records)
