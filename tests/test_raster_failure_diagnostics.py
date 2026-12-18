"""Raster failures preserve prior output and explain the actual malformed input."""

import pymupdf
import pytest

from airprint.raster import convert_pwg_to_pdf, convert_urf_to_pdf
from tests.test_raster_behavior import raster_file


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("damage", ["truncated-header", "missing-pixels", "zero-width"])
def test_failed_raster_conversion_preserves_prior_output_and_the_specific_failure(tmp_path, caplog, kind, damage):
    source = tmp_path / ("damaged." + kind.lower())
    if damage == "truncated-header":
        encoded = raster_file(kind, body=b"")[:-1]
        explanation = ("truncated", "header")
    elif damage == "missing-pixels":
        encoded = raster_file(kind, body=b"")
        explanation = ("expected 1024", "received 0")
    else:
        encoded = raster_file(kind, width=0)
        explanation = ("dimensions", "0x32")
    source.write_bytes(encoded)
    output = source.with_suffix(".pdf")
    with pymupdf.open() as previous:
        previous.new_page().insert_text((10, 20), "Previous conversion")
        previous.save(output)
    previous_contents = output.read_bytes()
    convert = convert_urf_to_pdf if kind == "URF" else convert_pwg_to_pdf
    assert convert(str(source)) == str(source)
    assert source.read_bytes() == encoded
    assert output.read_bytes() == previous_contents
    assert any(
        record.exc_info
        and isinstance(record.exc_info[1], ValueError)
        and all(part in str(record.exc_info[1]).lower() for part in explanation)
        for record in caplog.records
    )
