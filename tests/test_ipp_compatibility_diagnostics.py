"""Retained decoding entry points preserve signed values and explain incomplete input."""

import airprint_bridge as bridge
from tests.test_ipp_conformance import packet


def test_legacy_job_decoding_preserves_signed_image_shifts_and_identifies_them_in_diagnostics(caplog):
    document = b"%PDF-1.7\noriginal document bytes"
    raw = packet(2, job_attributes=(("x-image-shift", -150, 0x21),), document=document)
    options = bridge.extract_ipp_job_attributes(raw)
    assert options["x-image-shift"] == "-150"
    assert bridge.extract_document_data(raw) == document
    assert any(
        "attributes" in record.getMessage().casefold()
        and "x-image-shift" in record.getMessage()
        and "-150" in record.getMessage()
        for record in caplog.records
    )


def test_legacy_document_extraction_does_not_invent_data_for_a_missing_end_delimiter(caplog):
    assert bridge.extract_document_data(packet(2)[:-1]) == b""
    assert any(
        record.levelname == "WARNING" and "end-of-attributes" in record.getMessage().casefold()
        for record in caplog.records
    )
