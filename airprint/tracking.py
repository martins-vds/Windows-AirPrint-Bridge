"""Bounded job identity and history; Windows remains authoritative for queue state."""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pywintypes
import win32print

from .jobs import InvalidDocument, JobCancelled, JobProgress
from .limits import ResourceLimits
from .printers import printer_handle
from .settings import logger


class UnknownJob(LookupError):
    """The target does not identify a retained bridge job."""


class JobNotCancelable(ValueError):
    """The job has already finished or its queue identity is unavailable."""


class JobCapacityExceeded(RuntimeError):
    """The configured metadata budget is exhausted."""


@dataclass(frozen=True)
class TrackedJob:
    id: int
    printer: str
    name: str
    owner: str
    document_name: str
    created: float
    windows_id: int | None
    state: int | None
    reason: str
    finished: float | None
    cancel_requested: bool


@dataclass
class Submission:
    job: TrackedJob
    progress: JobProgress


def _windows_job(printer: str, identifier: int, document_name: str) -> dict | None:
    with printer_handle(printer) as handle:
        try:
            job = win32print.GetJob(handle, identifier, 2)
        except pywintypes.error as error:
            if error.winerror != 87:  # GetJob: ERROR_INVALID_PARAMETER means the job is absent.
                raise
            return None
    if job["pDocument"] != document_name:
        logger.warning("Windows reused job ID %d on %s; refusing the unrelated job", identifier, printer)
        return None
    return job


_QUEUE_STATES = (
    (0x100, 7, "job-canceled-at-device"),
    (0x04, 5, "processing-to-stop-point"),
    (0x80, 9, "job-completed-successfully"),
    (0x1000, 9, "queued-in-device"),
    (0x01, 4, "job-queued"),
    (0x02 | 0x20 | 0x40 | 0x200 | 0x400, 6, "printer-stopped"),
    (0x10, 5, "job-printing"),
    (0x08 | 0x4000, 5, "job-incoming"),
)


def _queue_state(status: int) -> tuple[int, str]:
    for flags, state, reason in _QUEUE_STATES:
        if status & flags:
            return state, reason
    return 3, "job-queued"


def _delete_windows_job(printer: str, identifier: int, ipp_identifier: int) -> None:
    with printer_handle(printer) as handle:
        try:
            win32print.SetJob(handle, identifier, 0, None, 5)  # JOB_CONTROL_DELETE
        except pywintypes.error as error:
            if error.winerror != 87:
                raise
            raise JobNotCancelable(ipp_identifier) from error


def _job_reason(job: TrackedJob, state: int, reason: str) -> str:
    if state == 7 and job.cancel_requested:
        return "job-canceled-by-user"
    return reason


def _failure_reason(error: Exception) -> str:
    return "document-format-error" if isinstance(error, InvalidDocument) else "aborted-by-system"


class JobRegistry:
    """Own only metadata and live cancellation signals, never document or spool files."""

    def __init__(
        self,
        path: Path,
        limits: ResourceLimits,
        *,
        clock: Callable[[], float] = time.time,
    ):
        self.path = path
        self.limits = limits
        self.clock = clock
        self._lock = threading.RLock()
        self._active: dict[int, threading.Event] = {}
        with self._database() as database:
            database.execute(
                """CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    printer TEXT NOT NULL, name TEXT NOT NULL, owner TEXT NOT NULL,
                    document_name TEXT NOT NULL, created REAL NOT NULL,
                    windows_id INTEGER, state INTEGER, reason TEXT NOT NULL,
                    finished REAL, cancel_requested INTEGER NOT NULL DEFAULT 0
                )"""
            )
            self._expire(database)

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        with self._lock, closing(sqlite3.connect(self.path, timeout=5)) as database, database:
            database.row_factory = sqlite3.Row
            database.execute("BEGIN IMMEDIATE")
            yield database

    def _expire(self, database: sqlite3.Connection) -> None:
        expired = database.execute(
            "SELECT id FROM jobs WHERE finished IS NOT NULL AND finished <= ?",
            (self.clock() - self.limits.finished_retention_minutes * 60,),
        ).fetchall()
        database.executemany(
            "DELETE FROM jobs WHERE id = ?", ((row[0],) for row in expired if row[0] not in self._active)
        )

    def _load(self, identifier: int, printer: str) -> TrackedJob:
        with self._database() as database:
            self._expire(database)
            row = database.execute("SELECT * FROM jobs WHERE id = ? AND printer = ?", (identifier, printer)).fetchone()
        if row is None:
            raise UnknownJob(identifier)
        return TrackedJob(**dict(row))

    def _state(self, job: TrackedJob, state: int | None, reason: str, *, finished: bool = False) -> TrackedJob:
        with self._database() as database:
            database.execute(
                "UPDATE jobs SET state = ?, reason = ?, finished = ? WHERE id = ? AND finished IS NULL",
                (state, reason, self.clock() if finished else None, job.id),
            )
        return self._load(job.id, job.printer)

    def _create(self, printer: str, name: str, owner: str) -> TrackedJob:
        document_name = f"{name} [AirPrint:{uuid.uuid4().hex}]"
        with self._database() as database:
            self._expire(database)
            count = database.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            if count >= self.limits.max_tracked_jobs:
                raise JobCapacityExceeded("Tracked-job metadata budget exhausted")
            cursor = database.execute(
                """INSERT INTO jobs (printer, name, owner, document_name, created, state, reason)
                   VALUES (?, ?, ?, ?, ?, 5, 'job-incoming')""",
                (printer, name, owner, document_name, self.clock()),
            )
            identifier = cursor.lastrowid
            if identifier is None or identifier > 2**31 - 1:
                raise JobCapacityExceeded("IPP job identifier space exhausted")
        return self._load(identifier, printer)

    def _started(self, job: TrackedJob, identifier: int) -> None:
        if type(identifier) is not int or identifier <= 0:
            raise ValueError("The document spooler did not return a valid Windows job ID")
        with self._database() as database:
            database.execute(
                "UPDATE jobs SET windows_id = ?, state = 5, reason = 'job-incoming' WHERE id = ?",
                (identifier, job.id),
            )

    def _reserve(self, printer: str, name: str, owner: str) -> tuple[TrackedJob, threading.Event]:
        with self._lock:
            job = self._create(printer, name, owner)
            cancelled = threading.Event()
            self._active[job.id] = cancelled
            return job, cancelled

    def _admit(self, printer: str, name: str, owner: str) -> tuple[TrackedJob, threading.Event]:
        try:
            return self._reserve(printer, name, owner)
        except JobCapacityExceeded:
            self.list(printer)
            return self._reserve(printer, name, owner)

    @contextmanager
    def submitting(self, printer: str, name: str, owner: str) -> Iterator[Submission]:
        job, cancelled = self._admit(printer, name, owner)
        progress = JobProgress(job.document_name, lambda identifier: self._started(job, identifier), cancelled)
        submission = Submission(job, progress)
        try:
            yield submission
            progress.check()
            submitted = self._load(job.id, printer)
            if submitted.windows_id is None:
                raise RuntimeError("The document spooler did not identify its Windows job")
            submission.job = self._state(submitted, 3, "job-queued")
        except JobCancelled:
            submission.job = self._state(job, 7, "job-canceled-by-user", finished=True)
            logger.info("IPP job %d cancelled while spooling", job.id)
        except Exception as error:
            self._state(job, 8, _failure_reason(error), finished=True)
            raise
        finally:
            with self._lock:
                self._active.pop(job.id)

    def get(self, identifier: int, printer: str) -> TrackedJob:
        with self._lock:
            job = self._load(identifier, printer)
            if job.finished is not None:
                return job
            active = identifier in self._active
            return self._refresh(job, active)

    def _refresh(self, job: TrackedJob, active: bool) -> TrackedJob:
        if job.windows_id is None:
            return self._preparing(job, active)
        native = _windows_job(job.printer, job.windows_id, job.document_name)
        if native is None:
            return self._missing(job, active)
        return self._native_state(job, native["Status"], active)

    def _preparing(self, job: TrackedJob, active: bool) -> TrackedJob:
        if not active:
            return self._state(job, 8, "aborted-by-system", finished=True)
        if job.cancel_requested:
            return self._state(job, 5, "processing-to-stop-point")
        return job

    def _native_state(self, job: TrackedJob, status: int, active: bool) -> TrackedJob:
        state, reason = _queue_state(status)
        if active and (state >= 7 or job.cancel_requested):
            return self._state(job, 5, "processing-to-stop-point")
        return self._state(job, state, _job_reason(job, state, reason), finished=state >= 7)

    def _missing(self, job: TrackedJob, active: bool) -> TrackedJob:
        if active:
            return self._state(job, 5, "processing-to-stop-point")
        if job.cancel_requested:
            return self._state(job, 7, "job-canceled-by-user", finished=True)
        logger.warning("Windows job %d disappeared; its final disposition is unknown", job.windows_id)
        return self._state(job, None, "", finished=True)

    def list(self, printer: str) -> list[TrackedJob]:
        with self._database() as database:
            self._expire(database)
            identifiers = [
                row[0] for row in database.execute("SELECT id FROM jobs WHERE printer = ? ORDER BY id", (printer,))
            ]
        return [job for identifier in identifiers if (job := self._listed(identifier, printer)) is not None]

    def _listed(self, identifier: int, printer: str) -> TrackedJob | None:
        try:
            return self.get(identifier, printer)
        except UnknownJob:
            logger.debug("IPP job %d expired while listing history", identifier)
            return None

    def cancel(self, identifier: int, printer: str) -> TrackedJob:
        job = self.get(identifier, printer)
        self._request_cancel(job)
        return self.get(identifier, printer)

    def _request_cancel(self, job: TrackedJob) -> None:
        with self._lock:
            job = self._load(job.id, job.printer)
            if job.finished is not None:
                raise JobNotCancelable(job.id)
            if not job.cancel_requested:
                self._cancel_active(job)

    def _cancel_active(self, job: TrackedJob) -> None:
        event = self._active.get(job.id)
        if job.windows_id is not None:
            self._delete(job)
        if event is not None:
            event.set()
        with self._database() as database:
            database.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job.id,))

    def _delete(self, job: TrackedJob) -> None:
        if job.windows_id is None:
            raise JobNotCancelable(job.id)
        native = _windows_job(job.printer, job.windows_id, job.document_name)
        if native is None or _queue_state(native["Status"])[0] >= 7:
            raise JobNotCancelable(job.id)
        _delete_windows_job(job.printer, job.windows_id, job.id)
