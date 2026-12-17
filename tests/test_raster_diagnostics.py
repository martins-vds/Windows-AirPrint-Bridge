"""Conversion failures identify the format and source while preserving the original file."""

import pytest

from airprint.limits import ResourceLimitExceeded, ResourceLimits
from airprint.raster import convert_pwg_to_pdf, convert_urf_to_pdf
from tests.test_raster_behavior import raster_file


@pytest.mark.parametrize("kind,convert", [("URF", convert_urf_to_pdf), ("PWG", convert_pwg_to_pdf)])
def test_corrupt_raster_conversion_does_not_claim_success_and_identifies_the_source(tmp_path, caplog, kind, convert):
    source = tmp_path / "input.bin"
    original = b"Not a raster document"
    source.write_bytes(original)
    assert convert(str(source)) == str(source)
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]
    assert any(
        record.levelname == "ERROR"
        and str(source) in record.getMessage()
        and kind.casefold() in record.getMessage().replace(str(source), "").casefold()
        and "failed" in record.getMessage().casefold()
        and record.exc_info
        and isinstance(record.exc_info[1], ValueError)
        for record in caplog.records
    )


@pytest.mark.parametrize("kind,convert", [("URF", convert_urf_to_pdf), ("PWG", convert_pwg_to_pdf)])
def test_raster_budget_rejection_keeps_the_input_and_explains_the_format_and_limit(tmp_path, caplog, kind, convert):
    source = tmp_path / "input.bin"
    original = raster_file(kind)
    source.write_bytes(original)
    with pytest.raises(ResourceLimitExceeded):
        convert(str(source), limits=ResourceLimits(max_request_bytes=1))
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]
    assert any(
        record.levelname == "WARNING"
        and str(source) in record.getMessage()
        and kind.casefold() in record.getMessage().replace(str(source), "").casefold()
        and "budget" in record.getMessage().casefold()
        and record.exc_info
        and isinstance(record.exc_info[1], ResourceLimitExceeded)
        for record in caplog.records
    )
