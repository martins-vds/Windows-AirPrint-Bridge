"""Native output honors explicit color and never guesses a protected PDF's password."""

import pymupdf
import pytest
from pymupdf.mupdf import PDF_ENCRYPT_AES_256, PDF_PERM_PRINT

from airprint.jobs import DocumentPasswordError, DocumentPermissionError, JobOptions
from airprint.windows import spool_to_printer
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("color_mode", [None, "color"])
def test_color_capable_output_is_not_silently_left_at_a_monochrome_queue_default(print_device, tmp_path, color_mode):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].Color = 1
    source = tmp_path / "red.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=72, height=72)
        page.draw_rect(page.rect, color=(1, 0, 0), fill=(1, 0, 0))
        document.save(source)
    options = JobOptions((210, 297), 1, color_mode, 3, "Color proof", "one-sided", (72, 72))
    spool_to_printer(str(source), "Canon", options=options)
    assert len(gdi.jobs) == 1
    assert gdi.jobs[0].page_colors == [(255, 0, 0)]


@pytest.mark.parametrize(
    "password,permissions,error,explanation",
    [
        (b"\xff", PDF_PERM_PRINT, DocumentPasswordError, "unlocked"),
        (b"incorrect", PDF_PERM_PRINT, DocumentPasswordError, "unlocked"),
        (None, PDF_PERM_PRINT, DocumentPasswordError, "unlocked"),
        (b"XXXX", 0, DocumentPermissionError, "permit printing"),
    ],
)
def test_protected_native_output_rejects_missing_invalid_or_unauthorized_credentials_with_a_useful_cause(
    print_device, tmp_path, password, permissions, error, explanation
):
    _, gdi, _, _ = print_device
    source = tmp_path / "protected.pdf"
    with pymupdf.open() as document:
        document.new_page(width=72, height=72)
        document.save(
            source,
            encryption=PDF_ENCRYPT_AES_256,
            owner_pw="owner-secret",
            user_pw="XXXX",
            permissions=permissions,
        )
    options = JobOptions((210, 297), 1, "color", 3, "Protected document", "one-sided", (72, 72))
    with pytest.raises(error, match="(?i)" + explanation):
        spool_to_printer(str(source), "Canon", options=options, document_password=password)
    assert not gdi.jobs
