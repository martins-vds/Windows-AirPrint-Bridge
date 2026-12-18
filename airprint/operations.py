"""IPP operations over validated requests and the persistent bridge job registry."""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass, field
from operator import attrgetter

from .capabilities import _build_printer_attributes
from .identification import Identification
from .ipp import (
    AttributeReader,
    _encode_attribute,
    _encode_date_time,
    _encode_enum_attribute,
    _encode_integer_attribute,
    _encode_text_attribute,
    build_ipp_response,
    parse_ipp_request,
)
from .jobs import (
    DocumentPasswordError,
    DocumentPermissionError,
    DocumentSpooler,
    InvalidDocument,
    JobOptions,
    spool_job,
)
from .limits import ResourceLimitExceeded, ResourceLimits
from .network import uri_authority
from .pending import StagingCapacityExceeded
from .requests import IPPError, Request, encode_field, read_fields
from .settings import IPP_PORT, logger
from .tracking import (
    JobCapacityExceeded,
    JobNotAuthorized,
    JobNotCancelable,
    JobRegistry,
    JobSelectionError,
    MultipleDocumentsNotSupported,
    TrackedJob,
    UnknownJob,
)
from .validation import DOCUMENT_FORMATS, JOB_TEMPLATE_ATTRIBUTES, document_password, validate_format, validate_job


def _selected(attributes: bytes, requested: set[str]) -> bytes:
    fields = read_fields(AttributeReader(b"\x00" * 8 + attributes + b"\x03", strict=True))
    selected = b"".join(encode_field(name, field.values) for name, field in fields.items() if name in requested)
    return attributes[:1] + selected if selected else b""


_TEMPLATE_FAMILIES = frozenset(
    {
        "copies",
        "finishings",
        "finishings-col",
        "media",
        "media-col",
        "media-size",
        "media-bottom-margin",
        "media-left-margin",
        "media-right-margin",
        "media-top-margin",
        "media-source",
        "media-type",
        "multiple-document-handling",
        "orientation-requested",
        "output-bin",
        "overrides",
        "page-ranges",
        "print-color-mode",
        "print-quality",
        "print-scaling",
        "printer-resolution",
        "sides",
    }
)


def _printer_selection(attributes: bytes, requested: set[str]) -> bytes:
    fields = read_fields(AttributeReader(b"\x00" * 8 + attributes + b"\x03", strict=True))
    template = {name for name in fields if name.rsplit("-", 1)[0] in _TEMPLATE_FAMILIES}
    selected = _expand_selection(
        requested, set(fields), {"job-template": template, "printer-description": set(fields) - template}
    )
    if "media-col-database" not in requested:
        selected.discard("media-col-database")
    return _selected(attributes, selected)


def _expand_selection(requested: set[str] | None, names: set[str], groups: dict[str, set[str]]) -> set[str]:
    if not requested or "all" in requested:
        return names
    selected = requested.copy()
    for name in requested:
        selected.update(groups.get(name, ()))
    return selected


def _job_times(job: TrackedJob, jobs: JobRegistry) -> bytes:
    parts = [_encode_integer_attribute("job-printer-up-time", jobs.uptime())]
    for suffix, value in (("creation", job.created), ("processing", job.processing), ("completed", job.finished)):
        name = f"time-at-{suffix}"
        parts.append(
            _encode_attribute(0x13, name, b"")
            if value is None
            else _encode_integer_attribute(name, max(0, min(2**31 - 1, int(value - jobs.origin))))
        )
        parts.append(_encode_date_time(f"date-time-at-{suffix}", value))
    return b"".join(parts)


def _job_description(job: TrackedJob, root: str, jobs: JobRegistry) -> bytes:
    return (
        _encode_integer_attribute("job-id", job.id)
        + _encode_text_attribute(0x45, "job-uri", f"{root}/job/{job.id}")
        + _encode_text_attribute(0x45, "job-printer-uri", root)
        + _encode_text_attribute(0x42, "job-name", job.name)
        + _encode_text_attribute(0x42, "job-originating-user-name", job.owner)
        + (
            _encode_text_attribute(0x45, "job-originating-user-uri", job.owner_uri)
            if job.owner_uri is not None
            else _encode_attribute(0x12, "job-originating-user-uri", b"")
        )
        + _encode_text_attribute(0x45, "job-uuid", job.uuid)
        + _job_times(job, jobs)
        + (
            _encode_attribute(0x12, "job-impressions", b"")
            if job.impressions is None
            else _encode_integer_attribute("job-impressions", job.impressions)
        )
        + _encode_integer_attribute("job-impressions-completed", job.impressions_completed)
    )


def _job_state_attributes(job: TrackedJob) -> bytes:
    if job.state is None:
        return (
            _encode_attribute(0x12, "job-state", b"")
            + _encode_attribute(0x12, "job-state-reasons", b"")
            + _encode_text_attribute(
                0x41, "job-state-message", "Windows no longer reports the job; final disposition is unknown."
            )
        )
    return (
        _encode_enum_attribute("job-state", job.state)
        + _encode_text_attribute(0x44, "job-state-reasons", job.reason)
        + _encode_text_attribute(0x41, "job-state-message", f"Job is {job.reason}.")
    )


def _job_attributes(
    job: TrackedJob,
    host: str,
    jobs: JobRegistry,
    requested: set[str] | None = None,
    *,
    secure: bool = False,
    port: int = IPP_PORT,
) -> bytes:
    root = f"{'ipps' if secure else 'ipp'}://{uri_authority(host, port)}/ipp/print"
    template = bytes.fromhex(JobOptions.restore(job.options).accepted_template) if job.options is not None else b""
    attributes = b"\x02" + _job_description(job, root, jobs) + template + _job_state_attributes(job)
    names = set(read_fields(AttributeReader(b"\x00" * 8 + attributes + b"\x03", strict=True)))
    selected = _expand_selection(
        requested,
        names,
        {"job-template": names & JOB_TEMPLATE_ATTRIBUTES, "job-description": names - JOB_TEMPLATE_ATTRIBUTES},
    )
    return _selected(attributes, selected)


def _job_phase(jobs: list[TrackedJob], which: str) -> list[TrackedJob]:
    if which == "all":
        return jobs
    finished = which == "completed"
    matches = [job for job in jobs if (job.finished is not None) == finished]
    return sorted(matches, key=attrgetter("finished"), reverse=True) if finished else matches


def _job_identifiers(request: Request) -> list[int]:
    identifiers = [value.integer() for value in request.values("job-ids", 0x21)]
    if any(identifier <= 0 for identifier in identifiers):
        raise IPPError(0x0400, "Job IDs must be positive")
    return identifiers


@dataclass
class Operations:
    request: Request
    printer: str
    host: str
    jobs: JobRegistry
    spooler: DocumentSpooler
    limits: ResourceLimits
    secure: bool = False
    tls_enabled: bool = False
    port: int = IPP_PORT
    identification: Identification | None = None
    _document_password: bytes | None = field(default=None, init=False, repr=False)

    def run(self) -> tuple[int, bytes]:
        operations = {
            2: self.print_job,
            4: self.validate_job,
            5: self.create_job,
            6: self.send_document,
            8: self.cancel_job,
            9: self.get_job_attributes,
            10: self.get_jobs,
            11: self.get_printer_attributes,
            0x39: self.cancel_my_jobs,
            0x3B: self.close_job,
            0x3C: self.identify_printer,
        }
        operation = operations.get(self.request.operation)
        if operation is None:
            raise IPPError(0x0501, f"Unsupported IPP operation 0x{self.request.operation:04X}")
        self._document_password = document_password(self.request, secure=self.secure)
        return operation()

    def validate_job(self) -> tuple[int, bytes]:
        validated = validate_job(self.request, self.printer, limits=self.limits)
        return (1 if validated.unsupported else 0), validated.unsupported

    def identify_printer(self) -> tuple[int, bytes]:
        self.request.printer_target()
        if self.identification is None:
            raise IPPError(0x0501, "Identify-Printer is not configured")
        self.identification.identify(self.request, self.printer)
        return 0, b""

    def print_job(self) -> tuple[int, bytes]:
        validated = validate_job(self.request, self.printer, limits=self.limits)
        with self.jobs.submitting(
            self.printer, validated.name, validated.owner, validated.options, owner_uri=validated.owner_uri
        ) as submission:
            spool_job(
                self.request.document,
                self.printer,
                self.spooler,
                limits=self.limits,
                progress=submission.progress,
                options=validated.options,
                document_password=self._document_password,
            )
        attributes = _job_attributes(submission.job, self.host, self.jobs, secure=self.secure, port=self.port)
        logger.info("Print-Job request %d created IPP job %d", self.request.id, submission.job.id)
        return (1 if validated.unsupported else 0), validated.unsupported + attributes

    def create_job(self) -> tuple[int, bytes]:
        validated = validate_job(self.request, self.printer, limits=self.limits)
        job = self.jobs.create(
            self.printer, validated.name, validated.owner, validated.options, owner_uri=validated.owner_uri
        )
        return (1 if validated.unsupported else 0), validated.unsupported + _job_attributes(
            job, self.host, self.jobs, secure=self.secure, port=self.port
        )

    def _owned_job(self) -> TrackedJob:
        job = self.jobs.get(self.request.job_target(), self.printer)
        if "requesting-user-name" in self.request.fields:
            owner = self.request.text("requesting-user-name", 0x42)
            if owner != job.owner:
                raise JobNotAuthorized(job.id)
        return job

    def send_document(self) -> tuple[int, bytes]:
        job = self._owned_job()
        if not self.request.values("last-document", 0x22):
            raise IPPError(0x0400, "Send-Document requires last-document")
        last = self.request.boolean("last-document")
        if not self.request.document and not last:
            raise IPPError(0x0400, "An empty Send-Document must be the last document")
        validate_format(self.request)
        job = self.jobs.receive(job.id, self.printer, self.request.document, self._document_password)
        if last:
            return self._close(job.id)
        return 0, _job_attributes(job, self.host, self.jobs, secure=self.secure, port=self.port)

    def close_job(self) -> tuple[int, bytes]:
        return self._close(self._owned_job().id)

    def _close(self, identifier: int) -> tuple[int, bytes]:
        with self.jobs.closing(identifier, self.printer) as submission:
            if submission.document is not None:
                if submission.job.options is None:
                    raise RuntimeError("The created job has no saved print settings")
                submission.progress.check()
                spool_job(
                    submission.document.path.read_bytes(),
                    self.printer,
                    self.spooler,
                    limits=self.limits,
                    progress=submission.progress,
                    options=JobOptions.restore(submission.job.options),
                    document_password=submission.document.password,
                )
        return 0, _job_attributes(submission.job, self.host, self.jobs, secure=self.secure, port=self.port)

    def cancel_my_jobs(self) -> tuple[int, bytes]:
        self.request.printer_target()
        owner = self.request.text("requesting-user-name", 0x42, default="anonymous")
        identifiers = _job_identifiers(self.request)
        try:
            self.jobs.cancel_many(self.printer, owner, identifiers or None)
        except JobSelectionError as error:
            statuses = {UnknownJob: 0x0406, JobNotCancelable: 0x0404, JobNotAuthorized: 0x0403}
            unsupported = b"\x05" + b"".join(
                _encode_integer_attribute("job-ids" if index == 0 else "", identifier)
                for index, identifier in enumerate(error.failures)
            )
            status = statuses[type(next(iter(error.failures.values())))]
            raise IPPError(status, "Selected jobs cannot all be canceled", unsupported) from error
        return 0, b""

    def cancel_job(self) -> tuple[int, bytes]:
        identifier = self.request.job_target()
        self.jobs.cancel(identifier, self.printer)
        logger.info("Cancellation accepted for IPP job %d", identifier)
        return 0, b""

    def get_job_attributes(self) -> tuple[int, bytes]:
        identifier = self.request.job_target()
        job = self.jobs.get(identifier, self.printer)
        return 0, _job_attributes(
            job, self.host, self.jobs, self.request.requested_attributes(), secure=self.secure, port=self.port
        )

    def get_jobs(self) -> tuple[int, bytes]:
        self.request.printer_target()
        if "job-ids" in self.request.fields:
            jobs = self._selected_jobs()
        else:
            jobs = self._listed_jobs()
        start = self.request.integer("first-index", default=1)
        limit = self.request.integer("limit", default=self.limits.max_tracked_jobs)
        if min(start, limit) <= 0:
            raise IPPError(0x0400, "Get-Jobs first-index and limit must be positive")
        requested = self.request.requested_attributes(default={"job-id", "job-uri"})
        selected = jobs[start - 1 : start - 1 + limit]
        return 0, b"".join(
            _job_attributes(job, self.host, self.jobs, requested, secure=self.secure, port=self.port)
            for job in selected
        )

    def _selected_jobs(self) -> list[TrackedJob]:
        if {"limit", "my-jobs", "which-jobs"}.intersection(self.request.fields):
            raise IPPError(0x040E, "job-ids conflicts with limit, my-jobs, and which-jobs")
        identifiers = set(_job_identifiers(self.request))
        return [job for job in self.jobs.list(self.printer) if job.id in identifiers]

    def _listed_jobs(self) -> list[TrackedJob]:
        which = self.request.text("which-jobs", default="not-completed")
        if which not in ("all", "completed", "not-completed"):
            field = self.request.fields["which-jobs"]
            raise IPPError(0x040B, "Unsupported which-jobs value", b"\x05" + encode_field("which-jobs", field.values))
        mine = self.request.boolean("my-jobs")
        owner = self.request.text("requesting-user-name", 0x42) if mine else None
        return self._matching_jobs(which, owner)

    def _matching_jobs(self, which: str, owner: str | None) -> list[TrackedJob]:
        jobs = self.jobs.list(self.printer)
        if owner is not None:
            jobs = [job for job in jobs if job.owner == owner]
        return _job_phase(jobs, which)

    def get_printer_attributes(self) -> tuple[int, bytes]:
        self.request.printer_target()
        mime = self.request.text("document-format", 0x49, default="application/octet-stream").lower()
        if mime not in DOCUMENT_FORMATS:
            raise IPPError(0x040A, "Unsupported document format")
        attributes = _build_printer_attributes(
            self.printer,
            self.host,
            tls_enabled=self.tls_enabled,
            jobs=self.jobs,
            port=self.port,
            identification=self.identification,
        )
        requested = {value.text() for value in self.request.values("requested-attributes", 0x44)}
        return 0, _printer_selection(attributes, requested)


def _perform(
    raw: bytes,
    printer: str,
    host: str,
    jobs: JobRegistry,
    spooler: DocumentSpooler,
    limits: ResourceLimits,
    secure: bool = False,
    tls_enabled: bool = False,
    port: int = IPP_PORT,
    identification: Identification | None = None,
) -> tuple[int, bytes]:
    try:
        request = Request.parse(raw)
    except (ValueError, UnicodeError, struct.error) as error:
        if isinstance(error, IPPError):
            raise
        raise IPPError(0x0400, str(error)) from error
    return Operations(request, printer, host, jobs, spooler, limits, secure, tls_enabled, port, identification).run()


_EXPECTED_ERRORS = {
    DocumentPasswordError: (0x0418, logging.WARNING, "the PDF could not be unlocked"),
    DocumentPermissionError: (0x0419, logging.WARNING, "the PDF does not permit printing"),
    InvalidDocument: (0x0411, logging.WARNING, "document data cannot be decoded"),
    UnknownJob: (0x0406, logging.INFO, "unknown or expired job"),
    JobNotCancelable: (0x0404, logging.INFO, "job cannot be cancelled"),
    JobCapacityExceeded: (0x0507, logging.WARNING, "tracked-job metadata budget exhausted"),
    ResourceLimitExceeded: (0x0408, logging.WARNING, "print job exceeds its resource budget"),
    StagingCapacityExceeded: (0x0507, logging.WARNING, "pending-document staging budget exhausted"),
    MultipleDocumentsNotSupported: (0x0509, logging.WARNING, "multiple-document jobs are not supported"),
    JobNotAuthorized: (0x0403, logging.WARNING, "requester does not own the job"),
}


def _operation_error(error: Exception, identifier: int) -> tuple[int, bytes]:
    for kind, (status, level, message) in _EXPECTED_ERRORS.items():
        if isinstance(error, kind):
            logger.log(level, "IPP request %d rejected: %s (%s)", identifier, message, error)
            return status, b""
    logger.exception("IPP request %d failed", identifier)
    return 0x0500, b""


def process_ipp(
    raw: bytes,
    printer: str,
    host: str,
    jobs: JobRegistry,
    spooler: DocumentSpooler,
    limits: ResourceLimits,
    *,
    secure: bool = False,
    tls_enabled: bool = False,
    port: int = IPP_PORT,
    identification: Identification | None = None,
) -> bytes:
    _, _, identifier, major, minor = parse_ipp_request(raw)
    try:
        status, attributes = _perform(
            raw, printer, host, jobs, spooler, limits, secure, tls_enabled, port, identification
        )
    except IPPError as error:
        logger.warning("IPP request %d rejected: %s", identifier, error)
        status, attributes = error.status, error.unsupported
        if status == 0x0503:
            major, minor = 2, 0
    except Exception as error:
        status, attributes = _operation_error(error, identifier)
    return build_ipp_response(identifier, status, attributes, major, minor)
