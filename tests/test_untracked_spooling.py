"""Untracked callers retain their title and tolerate already-cleaned staging files."""

from pathlib import Path

import pytest

from airprint.jobs import JobOptions, spool_job
from airprint.windows import spool_to_printer
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("removed_before_cleanup", [False, True])
def test_untracked_documents_keep_their_title_and_do_not_warn_when_external_cleanup_wins(
    print_device, tmp_path, caplog, removed_before_cleanup
):
    _, gdi, _, _ = print_device
    document = Path(make_pdf(tmp_path / "source.pdf")).read_bytes()
    staged = []

    def native_spool(file_path, printer_name, **settings):
        staged.append(Path(file_path))
        identifier = spool_to_printer(file_path, printer_name, **settings)
        if removed_before_cleanup:
            Path(file_path).unlink()
        return identifier

    spool_job(
        document,
        "Canon",
        native_spool,
        options=JobOptions(None, 2, "color", 3, "Local invoice"),
    )
    assert gdi.jobs[0].title == "Local invoice"
    assert gdi.jobs[0].state == "queued"
    assert len(gdi.jobs[0].page_colors) == 2
    assert all(not path.exists() for path in staged)
    assert not any(
        record.levelname == "WARNING" and "remove temporary" in record.getMessage().casefold()
        for record in caplog.records
    )
