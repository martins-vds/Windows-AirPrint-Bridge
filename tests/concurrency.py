"""Bounded schedule exploration; run through the Frontrun quality gate on Linux."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

import frontrun
import pytest

from airprint.jobs import JobOptions
from airprint.limits import ResourceLimits
from airprint.pending import PendingDocuments, StagingCapacityExceeded
from airprint.tracking import JobCapacityExceeded, JobNotCancelable, JobRegistry

PRINTER = "Concurrency test queue"
OPTIONS = JobOptions(None, 1, None, None, None)


@pytest.fixture
def resources(tmp_path):
    with ExitStack() as stack:

        def directory():
            return Path(stack.enter_context(TemporaryDirectory(dir=tmp_path)))

        yield stack, directory


def explore(setup, workers, invariant):
    result = frontrun.explore(
        setup=setup,
        workers=workers,
        invariant=invariant,
        max_executions=64,
        preemption_bound=2,
        timeout_per_run=5,
        total_timeout=45,
    )
    result.assert_holds()
    print(f"Frontrun explored {result.num_explored} schedules (limit 64, preemption bound 2)")


def test_competing_documents_cannot_overcommit_staging(resources):
    stack, directory = resources
    data = b"private pending document"

    class State:
        def __init__(self):
            self.pending = PendingDocuments(directory(), ResourceLimits(max_staged_bytes=len(data)))
            stack.callback(self.pending.close)
            self.accepted: dict[int, bool] = {}

        def submit(self, identifier):
            try:
                self.pending.put(identifier, data)
                self.accepted[identifier] = True
            except StagingCapacityExceeded:
                self.accepted[identifier] = False

    def invariant(state):
        assert sorted(state.accepted.values()) == [False, True]
        for identifier, accepted in state.accepted.items():
            document = state.pending.get(identifier)
            if accepted:
                assert document is not None and document.path.read_bytes() == data
                state.pending.release(identifier)
            else:
                assert document is None
        state.pending.put(3, data)
        document = state.pending.get(3)
        assert document is not None and document.path.read_bytes() == data
        return True

    explore(State, [lambda state: state.submit(1), lambda state: state.submit(2)], invariant)


def test_releasing_a_document_racing_an_upload_preserves_reusable_capacity(resources):
    stack, directory = resources
    data = b"private pending document"

    class State:
        def __init__(self):
            self.pending = PendingDocuments(directory(), ResourceLimits(max_staged_bytes=len(data)))
            stack.callback(self.pending.close)
            self.pending.put(1, data)
            self.accepted = False

        def upload(self):
            try:
                self.pending.put(2, data)
                self.accepted = True
            except StagingCapacityExceeded:
                self.accepted = False

        def release(self):
            self.pending.release(1)

    def invariant(state):
        assert state.pending.get(1) is None
        if not state.accepted:
            assert state.pending.get(2) is None
            state.pending.put(2, data)
        document = state.pending.get(2)
        assert document is not None and document.path.read_bytes() == data
        state.pending.release(2)
        state.pending.put(3, data)
        return True

    explore(State, [State.upload, State.release], invariant)


def test_competing_job_creation_cannot_overcommit_the_history_budget(resources):
    stack, directory = resources

    class State:
        def __init__(self):
            self.jobs = JobRegistry(directory() / "jobs.sqlite3", ResourceLimits(max_tracked_jobs=1))
            stack.callback(self.jobs.close)
            self.accepted: dict[str, int | None] = {}

        def create(self, name):
            try:
                self.accepted[name] = self.jobs.create(PRINTER, name, "alice", OPTIONS).id
            except JobCapacityExceeded:
                self.accepted[name] = None

    def invariant(state):
        accepted = [(name, identifier) for name, identifier in state.accepted.items() if identifier is not None]
        assert len(state.accepted) == 2 and len(accepted) == 1
        jobs = state.jobs.list(PRINTER)
        assert [(job.name, job.id) for job in jobs] == accepted
        assert jobs[0].owner == "alice" and jobs[0].finished is None
        return True

    explore(State, [lambda state: state.create("first"), lambda state: state.create("second")], invariant)


def test_cancellation_racing_document_arrival_cannot_resurrect_or_leak_the_job(resources):
    stack, directory = resources
    data = b"document awaiting closure"

    class State:
        def __init__(self):
            self.jobs = JobRegistry(directory() / "jobs.sqlite3", ResourceLimits(max_staged_bytes=len(data)))
            stack.callback(self.jobs.close)
            self.identifier = self.jobs.create(PRINTER, "invoice", "alice", OPTIONS).id

        def receive(self):
            try:
                self.jobs.receive(self.identifier, PRINTER, data)
            except JobNotCancelable:
                assert self.jobs.get(self.identifier, PRINTER).state == 7

        def cancel(self):
            self.jobs.cancel(self.identifier, PRINTER)

    def invariant(state):
        job = state.jobs.get(state.identifier, PRINTER)
        assert job.state == 7 and job.finished is not None
        assert job.reason == "job-canceled-by-user"
        assert state.jobs.pending.get(state.identifier) is None
        replacement = state.jobs.create(PRINTER, "replacement", "alice", OPTIONS)
        state.jobs.receive(replacement.id, PRINTER, data)
        document = state.jobs.pending.get(replacement.id)
        assert document is not None and document.path.read_bytes() == data
        return True

    explore(State, [State.receive, State.cancel], invariant)


def test_shutdown_racing_document_arrival_preserves_terminal_history_and_removes_staging(resources):
    stack, directory = resources

    class State:
        def __init__(self):
            self.path = directory() / "jobs.sqlite3"
            self.jobs = JobRegistry(self.path, ResourceLimits())
            stack.callback(self.jobs.close)
            self.identifier = self.jobs.create(PRINTER, "invoice", "alice", OPTIONS).id

        def receive(self):
            try:
                self.jobs.receive(self.identifier, PRINTER, b"document awaiting closure")
            except RuntimeError as error:
                if str(error) != "The job registry is closed":
                    raise

        def shutdown(self):
            self.jobs.close()

    def invariant(state):
        assert state.jobs.pending.get(state.identifier) is None
        recovered = JobRegistry(state.path, ResourceLimits())
        try:
            job = recovered.get(state.identifier, PRINTER)
            assert job.state == 8 and job.finished is not None
            assert job.reason == "aborted-by-system"
        finally:
            recovered.close()
        return True

    explore(State, [State.receive, State.shutdown], invariant)
