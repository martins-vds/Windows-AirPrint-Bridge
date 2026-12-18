"""Confidential staging cannot follow links or create unprotected ancestor paths."""

import os

import pytest

from airprint.limits import ResourceLimits
from airprint.pending import PendingDocuments


def test_staging_refuses_a_missing_parent_instead_of_creating_unprotected_ancestors(tmp_path):
    parent = tmp_path / "not-provisioned"
    with pytest.raises(FileNotFoundError):
        PendingDocuments(parent / "pending", ResourceLimits())
    assert not parent.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink and mode behavior; Windows uses protected DACLs")
def test_staging_refuses_a_real_symlink_without_modifying_its_target(tmp_path):
    target = tmp_path / "operator-files"
    target.mkdir()
    target.chmod(0o755)
    note = target / "keep.txt"
    note.write_text("Retain this note", encoding="utf-8")
    link = tmp_path / "pending"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(OSError, match="link"):
        PendingDocuments(link, ResourceLimits())
    assert target.stat().st_mode & 0o777 == 0o755
    assert note.read_text(encoding="utf-8") == "Retain this note"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; Windows uses protected DACLs")
def test_existing_staging_is_made_private_before_documents_are_accepted(tmp_path):
    directory = tmp_path / "pending"
    directory.mkdir()
    directory.chmod(0o755)
    staging = PendingDocuments(directory, ResourceLimits())
    try:
        assert directory.stat().st_mode & 0o777 == 0o700
    finally:
        staging.close()
