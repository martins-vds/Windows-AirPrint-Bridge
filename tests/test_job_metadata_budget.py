"""Metadata budgets count the bytes a real UTF-8 consumer must persist."""

import pytest

from airprint.jobs import JobOptions
from airprint.limits import ResourceLimitExceeded


def test_unicode_job_metadata_cannot_exceed_its_persisted_byte_budget(tmp_path):
    options = JobOptions((210, 297), 1, "color", 3, "\U0001f600" * 63, "one-sided", (72, 72), 7, 1)
    destination = tmp_path / "job-options.json"
    destination.write_text(options.serialize(maximum=4096), encoding="utf-8")
    with pytest.raises(ResourceLimitExceeded, match="Job metadata"):
        options.serialize(maximum=destination.stat().st_size - 1)
