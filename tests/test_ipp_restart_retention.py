"""Recovered submissions consume finished-history quota only for the retention period."""

import subprocess
import sys

from airprint.limits import ResourceLimits
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_a_recovered_orphan_is_completed_history_and_releases_capacity_after_retention(
    running_bridge, pdf_document, tmp_path
):
    database = tmp_path / "interrupted.sqlite3"
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import conftest
import os
import sys
from pathlib import Path
from airprint.limits import ResourceLimits
from airprint.tracking import JobRegistry

with JobRegistry(Path(sys.argv[1]), ResourceLimits()).submitting("Canon", "Interrupted", "alice") as submission:
    print(submission.job.id, flush=True)
    os._exit(73)
""",
            str(database),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert interrupted.returncode == 73, interrupted.stderr
    identifier = int(interrupted.stdout.strip())
    now = [0.0]
    with running_bridge(path=database, limits=ResourceLimits(max_tracked_jobs=1), clock=lambda: now[0]) as address:
        _, history = response_groups(
            _post(
                address,
                packet(
                    10, operation_attributes=(("which-jobs", "completed", 0x44), ("requested-attributes", "all", 0x44))
                ),
            )
        )
        assert history[2]["job-id"] == (0x21, [identifier])
        assert history[2]["job-originating-user-name"] == (0x42, ["alice"])
        assert history[2]["job-state"] == (0x23, [8])
        assert _submit(address, pdf_document)[0][2] == 0x0507
        now[0] += 600
        assert _job(address, identifier)[0][2] == 0x0406
        header, fresh = _submit(address, pdf_document)
        assert header[2] == 0
        assert fresh[2]["job-id"][1][0] > identifier
