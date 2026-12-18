"""Rejected staging leaves both existing documents and reusable capacity intact."""

import pytest

from airprint.limits import ResourceLimitExceeded, ResourceLimits
from airprint.pending import PendingDocuments


def test_an_oversized_pending_document_explains_which_budget_it_exceeds_and_leaves_no_file(tmp_path):
    directory = tmp_path / "pending"
    staging = PendingDocuments(directory, ResourceLimits(max_request_bytes=1024))
    try:
        with pytest.raises(ResourceLimitExceeded, match="(?i)pending document"):
            staging.put(1, b"x" * 1025)
        assert staging.get(1) is None
        assert not list(directory.iterdir())
        staging.put(1, b"Accepted")
        document = staging.get(1)
        assert document is not None and document.path.read_bytes() == b"Accepted"
    finally:
        staging.close()


def test_a_duplicate_upload_explains_the_conflict_without_overwriting_the_staged_document(tmp_path):
    staging = PendingDocuments(tmp_path / "pending", ResourceLimits())
    try:
        staging.put(1, b"First document")
        with pytest.raises(ValueError, match="(?i)already staged"):
            staging.put(1, b"Replacement")
        original = staging.get(1)
        assert original is not None and original.path.read_bytes() == b"First document"
        staging.release(1)
        staging.put(1, b"Replacement")
        replacement = staging.get(1)
        assert replacement is not None and replacement.path.read_bytes() == b"Replacement"
    finally:
        staging.close()
