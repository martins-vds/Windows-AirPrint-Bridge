"""Previously written jobs remain identifiable after an application upgrade."""

import base64
import json
import sqlite3
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from airprint.limits import ResourceLimits
from airprint.tracking import JobRegistry, JobRegistryInUse
from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


def test_upgrading_a_real_legacy_registry_preserves_history_uptime_and_new_job_allocation(running_bridge, tmp_path):
    fixture = json.loads((Path(__file__).with_name("fixtures") / "pre_everywhere_registry.json").read_text())
    database = tmp_path / "upgraded.sqlite3"
    database.write_bytes(zlib.decompress(base64.b64decode(fixture["database_zlib_base64"])))
    identities = []
    for now, expected_uptime in ((1200, 200), (1300, 300)):
        with running_bridge(path=database, clock=lambda: now) as address:
            header, sequence = response_sequence(
                _post(
                    address,
                    packet(
                        10,
                        operation_attributes=(("which-jobs", "all", 0x44), ("requested-attributes", "all", 0x44)),
                    ),
                )
            )
            assert header[2] == 0
            jobs = [attributes for tag, attributes in sequence if tag == 2]
            assert len(jobs) == 2
            by_id = {job["job-id"][1][0]: job for job in jobs}
            for identifier, name, owner, created, state in (
                (1, "Legacy report", "alice", 1000, 8),
                (2, "Legacy stopped", "bob", 1100, 7),
            ):
                job = by_id[identifier]
                assert job["job-name"] == (0x42, [name])
                assert job["job-originating-user-name"] == (0x42, [owner])
                assert job["job-state"] == (0x23, [state])
                assert job["date-time-at-creation"] == (0x31, [datetime.fromtimestamp(created, timezone.utc)])
                assert job["time-at-creation"] == (0x21, [created - 1000])
                assert job["job-printer-up-time"] == (0x21, [expected_uptime])
            current = tuple(job["job-uuid"][1][0] for job in jobs)
            assert len({uuid.UUID(value) for value in current}) == 2
            identities.append(current)
            _, printer = response_groups(_post(address, packet(11)))
            assert printer[4]["printer-up-time"] == (0x21, [expected_uptime])
            if now == 1300:
                header, created = response_groups(_post(address, packet(5)))
                assert header[2] == 0 and created[2]["job-id"][1][0] > 2
    assert identities[0] == identities[1]


def test_registry_ownership_is_released_but_a_closed_instance_cannot_resume_using_the_database(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    original = JobRegistry(path, ResourceLimits())
    try:
        with pytest.raises(JobRegistryInUse) as busy:
            JobRegistry(path, ResourceLimits())
        assert str(path) in str(busy.value)
        assert isinstance(busy.value.__cause__, sqlite3.OperationalError)
        original.close()
        successor = JobRegistry(path, ResourceLimits())
        try:
            with pytest.raises(RuntimeError, match="closed"):
                original.list("Canon")
            assert successor.list("Canon") == []
        finally:
            successor.close()
    finally:
        original.close()
