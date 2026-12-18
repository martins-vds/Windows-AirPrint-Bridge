"""Bounded job identity and history; Windows remains authoritative for queue state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

import pywintypes
import win32print

from .jobs import InvalidDocument, JobCancelled, JobOptions, JobProgress
from .limits import ResourceLimits
from .pending import PendingDocument, PendingDocuments
from .printers import printer_handle
from .settings import logger


class UnknownJob(LookupError):
    """The target does not identify a retained bridge job."""


class JobNotCancelable(ValueError):
    """The job has already finished or its queue identity is unavailable."""


class JobCapacityExceeded(RuntimeError):
    """The configured metadata budget is exhausted."""


class JobRegistryInUse(RuntimeError):
    """Another live registry owns this printer's pending documents."""


class MultipleDocumentsNotSupported(ValueError):
    """This single-document printer already received a document."""


class JobNotAuthorized(PermissionError):
    """The requester does not own every selected job."""


class JobSelectionError(ValueError):
    def __init__(self, failures: dict[int, UnknownJob | JobNotCancelable | JobNotAuthorized]):
        super().__init__("The selected jobs cannot all be canceled")
        self.failures = failures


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
    uuid: str = ""
    processing: float | None = None
    impressions: int | None = None
    impressions_completed: int = 0
    options: str | None = None
    closed: bool = True
    document_received: bool = False
    updated: float = 0
    owner_uri: str | None = None


@dataclass
class Submission:
    job: TrackedJob
    progress: JobProgress
    document: PendingDocument | None = None


_JOB_COLUMNS = {
    "owner_uri": "TEXT",
    "uuid": "TEXT NOT NULL DEFAULT ''",
    "processing": "REAL",
    "impressions": "INTEGER",
    "impressions_completed": "INTEGER NOT NULL DEFAULT 0",
    "options": "TEXT",
    "closed": "INTEGER NOT NULL DEFAULT 1",
    "document_received": "INTEGER NOT NULL DEFAULT 0",
    "updated": "REAL NOT NULL DEFAULT 0",
}


def _migrate(database: sqlite3.Connection) -> None:
    columns = {row["name"] for row in database.execute("PRAGMA table_info(jobs)")}
    for name, declaration in _JOB_COLUMNS.items():
        if name not in columns:
            database.execute(f"ALTER TABLE jobs ADD COLUMN {name} {declaration}")
    _backfill_jobs(database)
    database.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")


def _backfill_jobs(database: sqlite3.Connection) -> None:
    for row in database.execute("SELECT id FROM jobs WHERE uuid = ''").fetchall():
        database.execute("UPDATE jobs SET uuid = ? WHERE id = ?", (uuid.uuid4().urn, row["id"]))
    database.execute("UPDATE jobs SET updated = created WHERE updated = 0")


def _origin(database: sqlite3.Connection, now: float) -> float:
    row = database.execute("SELECT value FROM metadata WHERE key = 'origin'").fetchone()
    if row is not None:
        return float(row[0])
    earliest = database.execute("SELECT MIN(created) FROM jobs").fetchone()[0]
    origin = min(now, earliest) if earliest is not None else now
    database.execute("INSERT INTO metadata VALUES ('origin', ?)", (str(origin),))
    return origin


def _observed(database: sqlite3.Connection, key: str, value: bytes, now: float) -> float:
    fingerprint = hashlib.sha256(value).hexdigest()
    row = database.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
    if row is not None:
        previous, changed = json.loads(row[0])
        if previous == fingerprint:
            return float(changed)
    database.execute("INSERT OR REPLACE INTO metadata VALUES (?, ?)", (key, json.dumps([fingerprint, now])))
    return now


def _exclusive_owner(path: Path) -> sqlite3.Connection:
    owner = sqlite3.connect(path.with_name(path.name + ".owner"), timeout=0, check_same_thread=False)
    try:
        owner.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError as error:
        owner.close()
        if error.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise JobRegistryInUse(f"Another bridge owns the job registry at {path}") from error
    return owner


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
    return error.reason if isinstance(error, InvalidDocument) else "aborted-by-system"


class JobRegistry:
    """Own job identity, bounded pending documents, and live cancellation signals."""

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
        self._closed = False
        self._resources = ExitStack()
        try:
            owner = _exclusive_owner(path)
            self._resources.callback(owner.close)
            self.pending = PendingDocuments(path.with_name(path.name + ".pending"), limits)
            self._resources.callback(self.pending.close)
            self._initialize()
        except BaseException:
            self._resources.close()
            raise

    def _initialize(self) -> None:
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
            _migrate(database)
            self.origin = _origin(database, self.clock())
            database.execute(
                """UPDATE jobs SET state = 8, reason = 'aborted-by-system', closed = 1, finished = ?
                   WHERE closed = 0 AND finished IS NULL""",
                (self.clock(),),
            )
            self._expire(database)

    @contextmanager
    def _database(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise RuntimeError("The job registry is closed")
            with closing(sqlite3.connect(self.path, timeout=5)) as database, database:
                database.row_factory = sqlite3.Row
                database.execute("BEGIN IMMEDIATE")
                yield database

    def _expire(self, database: sqlite3.Connection) -> None:
        timed_out = database.execute(
            "SELECT id FROM jobs WHERE closed = 0 AND finished IS NULL AND updated <= ?",
            (self.clock() - self.limits.multi_operation_timeout_seconds,),
        ).fetchall()
        for row in timed_out:
            if row[0] not in self._active:
                database.execute(
                    """UPDATE jobs SET state = 8, reason = 'aborted-by-system', closed = 1, finished = ?
                       WHERE id = ?""",
                    (self.clock(), row[0]),
                )
                self.pending.release(row[0])
                logger.warning("IPP job %d aborted after its multi-operation timeout", row[0])
        expired = database.execute(
            "SELECT id FROM jobs WHERE finished IS NOT NULL AND finished <= ?",
            (self.clock() - self.limits.finished_retention_minutes * 60,),
        ).fetchall()
        database.executemany(
            "DELETE FROM jobs WHERE id = ?", ((row[0],) for row in expired if row[0] not in self._active)
        )

    def observe_printer(self, printer: str, configuration: bytes, state: bytes) -> tuple[float, float, float]:
        now = self.clock()
        with self._database() as database:
            configured = _observed(database, "printer-configuration:" + printer, configuration, now)
            changed = _observed(database, "printer-state:" + printer, state, now)
        return now, configured, changed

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

    def _create(
        self,
        printer: str,
        name: str,
        owner: str,
        options: JobOptions | None = None,
        *,
        open_job: bool = False,
        owner_uri: str | None = None,
    ) -> TrackedJob:
        identifier_uuid = uuid.uuid4()
        document_name = f"{name} [AirPrint:{identifier_uuid.hex}]"
        now = self.clock()
        with self._database() as database:
            self._expire(database)
            saved_options = self._job_metadata(database, options)
            state, reason, processing = (4, "job-data-insufficient", None) if open_job else (5, "job-incoming", now)
            cursor = database.execute(
                """INSERT INTO jobs
                   (printer, name, owner, document_name, created, state, reason, uuid, options, closed, updated, processing, owner_uri)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    printer,
                    name,
                    owner,
                    document_name,
                    now,
                    state,
                    reason,
                    identifier_uuid.urn,
                    saved_options,
                    not open_job,
                    now,
                    processing,
                    owner_uri,
                ),
            )
            identifier = cursor.lastrowid
            if identifier is None or identifier > 2**31 - 1:
                raise JobCapacityExceeded("IPP job identifier space exhausted")
        return self._load(identifier, printer)

    def _job_metadata(self, database: sqlite3.Connection, options: JobOptions | None) -> str | None:
        count = database.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        if count >= self.limits.max_tracked_jobs:
            raise JobCapacityExceeded("Tracked-job metadata budget exhausted")
        return options.serialize(maximum=self.limits.max_job_metadata_bytes) if options is not None else None

    def _started(self, job: TrackedJob, identifier: int) -> None:
        if type(identifier) is not int or identifier <= 0:
            raise ValueError("The document spooler did not return a valid Windows job ID")
        with self._database() as database:
            database.execute(
                "UPDATE jobs SET windows_id = ?, state = 5, reason = 'job-incoming' WHERE id = ?",
                (identifier, job.id),
            )

    def _planned(self, job: TrackedJob, impressions: int) -> None:
        with self._database() as database:
            database.execute("UPDATE jobs SET impressions = ? WHERE id = ?", (impressions, job.id))

    def _reserve(
        self,
        printer: str,
        name: str,
        owner: str,
        options: JobOptions | None = None,
        *,
        open_job: bool = False,
        owner_uri: str | None = None,
    ) -> tuple[TrackedJob, threading.Event]:
        with self._lock:
            job = self._create(printer, name, owner, options, open_job=open_job, owner_uri=owner_uri)
            cancelled = threading.Event()
            if not open_job:
                self._active[job.id] = cancelled
            return job, cancelled

    def _admit(
        self,
        printer: str,
        name: str,
        owner: str,
        options: JobOptions | None = None,
        *,
        open_job: bool = False,
        owner_uri: str | None = None,
    ) -> tuple[TrackedJob, threading.Event]:
        try:
            return self._reserve(printer, name, owner, options, open_job=open_job, owner_uri=owner_uri)
        except JobCapacityExceeded:
            self.list(printer)
            return self._reserve(printer, name, owner, options, open_job=open_job, owner_uri=owner_uri)

    def create(
        self, printer: str, name: str, owner: str, options: JobOptions, *, owner_uri: str | None = None
    ) -> TrackedJob:
        return self._admit(printer, name, owner, options, open_job=True, owner_uri=owner_uri)[0]

    @contextmanager
    def submitting(
        self, printer: str, name: str, owner: str, options: JobOptions | None = None, *, owner_uri: str | None = None
    ) -> Iterator[Submission]:
        job, cancelled = self._admit(printer, name, owner, options, owner_uri=owner_uri)
        with self._producing(job, cancelled) as submission:
            yield submission

    @contextmanager
    def _producing(
        self, job: TrackedJob, cancelled: threading.Event, document: PendingDocument | None = None
    ) -> Iterator[Submission]:
        progress = JobProgress(
            job.document_name,
            lambda identifier: self._started(job, identifier),
            cancelled,
            lambda count: self._planned(job, count),
        )
        submission = Submission(job, progress, document)
        try:
            yield submission
            progress.check()
            submission.job = self._submitted(job)
        except JobCancelled:
            submission.job = self._state(job, 7, "job-canceled-by-user", finished=True)
            logger.info("IPP job %d cancelled while spooling", job.id)
        except Exception as error:
            self._state(job, 8, _failure_reason(error), finished=True)
            raise
        finally:
            with self._lock:
                self._active.pop(job.id)
                self.pending.release(job.id)

    def _submitted(self, job: TrackedJob) -> TrackedJob:
        submitted = self._load(job.id, job.printer)
        if submitted.windows_id is not None:
            return self._state(submitted, 3, "job-queued")
        if submitted.impressions != 0:
            raise RuntimeError("The document spooler did not identify its Windows job")
        return self._state(submitted, 9, "job-completed-successfully", finished=True)

    def _open_job(self, identifier: int, printer: str) -> TrackedJob:
        job = self.get(identifier, printer)
        if job.closed or job.finished is not None:
            raise JobNotCancelable(identifier)
        return job

    def receive(self, identifier: int, printer: str, data: bytes, password: bytes | None = None) -> TrackedJob:
        with self._lock:
            job = self._open_job(identifier, printer)
            if data:
                if job.document_received:
                    raise MultipleDocumentsNotSupported(identifier)
                self.pending.put(identifier, data, password)
            with self._database() as database:
                database.execute(
                    "UPDATE jobs SET document_received = ?, updated = ? WHERE id = ?",
                    (job.document_received or bool(data), self.clock(), identifier),
                )
            return self._load(identifier, printer)

    @contextmanager
    def closing(self, identifier: int, printer: str) -> Iterator[Submission]:
        with self._lock:
            job = self._open_job(identifier, printer)
            document = self.pending.get(identifier)
            with self._database() as database:
                database.execute(
                    "UPDATE jobs SET closed = 1, processing = ?, state = 5, reason = 'job-incoming' WHERE id = ?",
                    (self.clock(), identifier),
                )
            job = self._load(identifier, printer)
            cancelled = threading.Event()
            if document is not None:
                self._active[identifier] = cancelled
            else:
                self._planned(job, 0)
                job = self._state(job, 9, "job-completed-successfully", finished=True)
        if document is None:
            yield Submission(job, JobProgress(job.document_name, lambda native: self._started(job, native), cancelled))
        else:
            with self._producing(job, cancelled, document) as submission:
                yield submission

    def uptime(self) -> int:
        return max(1, min(2**31 - 1, int(self.clock() - self.origin)))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                with self._database() as database:
                    database.execute(
                        """UPDATE jobs SET state = 8, reason = 'aborted-by-system', closed = 1, finished = ?
                           WHERE closed = 0 AND finished IS NULL""",
                        (self.clock(),),
                    )
            finally:
                self._closed = True
                self._resources.close()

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
        with self._database() as database:
            database.execute(
                """UPDATE jobs SET impressions = COALESCE(impressions, NULLIF(?, 0)),
                   impressions_completed = MAX(impressions_completed, ?) WHERE id = ?""",
                (native["TotalPages"], native["PagesPrinted"], job.id),
            )
        return self._native_state(job, native["Status"], active)

    def _preparing(self, job: TrackedJob, active: bool) -> TrackedJob:
        if active:
            return self._active_preparing(job)
        if job.cancel_requested:
            return self._state(job, 7, "job-canceled-by-user", finished=True)
        if not job.closed:
            return job
        return self._state(job, 8, "aborted-by-system", finished=True)

    def _active_preparing(self, job: TrackedJob) -> TrackedJob:
        if job.closed and job.cancel_requested:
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
        else:
            self.pending.release(job.id)
        with self._database() as database:
            database.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job.id,))

    def _delete(self, job: TrackedJob) -> None:
        if job.windows_id is None:
            raise JobNotCancelable(job.id)
        self._check_cancelable_native(job)
        _delete_windows_job(job.printer, job.windows_id, job.id)

    def _check_cancelable_native(self, job: TrackedJob) -> None:
        if job.windows_id is None:
            return
        native = _windows_job(job.printer, job.windows_id, job.document_name)
        if native is None or _queue_state(native["Status"])[0] >= 7:
            raise JobNotCancelable(job.id)

    def _cancel_candidate(self, identifier: int, printer: str, owner: str) -> TrackedJob:
        job = self.get(identifier, printer)
        if job.owner != owner:
            raise JobNotAuthorized(job.id)
        if job.finished is not None:
            raise JobNotCancelable(job.id)
        self._check_cancelable_native(job)
        return job

    def _cancel_selection(self, printer: str, owner: str, identifiers: Sequence[int]) -> Sequence[TrackedJob]:
        jobs = []
        failures: dict[int, UnknownJob | JobNotCancelable | JobNotAuthorized] = {}
        for identifier in dict.fromkeys(identifiers):
            try:
                jobs.append(self._cancel_candidate(identifier, printer, owner))
            except (UnknownJob, JobNotCancelable, JobNotAuthorized) as error:
                failures[identifier] = error
        if failures:
            raise JobSelectionError(failures)
        return jobs

    def cancel_many(self, printer: str, owner: str, identifiers: Sequence[int] | None = None) -> None:
        with self._lock:
            if identifiers is None:
                identifiers = self._unfinished_jobs(printer, owner)
            jobs = self._cancel_selection(printer, owner, identifiers)
            for job in jobs:
                self._request_cancel(job)
                self.get(job.id, printer)

    def _unfinished_jobs(self, printer: str, owner: str) -> Sequence[int]:
        return [job.id for job in self.list(printer) if job.owner == owner and job.finished is None]
