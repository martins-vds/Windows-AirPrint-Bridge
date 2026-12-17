"""IPP operations over validated requests and the persistent bridge job registry."""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass

from .capabilities import _build_printer_attributes
from .ipp import (
    AttributeReader,
    _encode_attribute,
    _encode_enum_attribute,
    _encode_integer_attribute,
    _encode_text_attribute,
    build_ipp_response,
    parse_ipp_request,
)
from .jobs import DocumentSpooler, InvalidDocument, spool_job
from .limits import ResourceLimitExceeded, ResourceLimits
from .requests import IPPError, Request, encode_field, read_fields
from .settings import IPP_PORT, logger
from .tracking import JobCapacityExceeded, JobNotCancelable, JobRegistry, TrackedJob, UnknownJob
from .validation import validate_job


def _selected(attributes: bytes, requested: set[str] | None) -> bytes:
    if requested is None:
        return attributes
    fields = read_fields(AttributeReader(b"\x00" * 8 + attributes + b"\x03", strict=True))
    selected = b"".join(encode_field(name, field.values) for name, field in fields.items() if name in requested)
    return attributes[:1] + selected if selected else b""


def _job_attributes(job: TrackedJob, host: str, requested: set[str] | None = None) -> bytes:
    root = f"ipp://{host}:{IPP_PORT}/ipp/print"
    attributes = (
        _encode_integer_attribute("job-id", job.id)
        + _encode_text_attribute(0x45, "job-uri", f"{root}/job/{job.id}")
        + _encode_text_attribute(0x45, "job-printer-uri", root)
        + _encode_text_attribute(0x42, "job-name", job.name)
        + _encode_text_attribute(0x42, "job-originating-user-name", job.owner)
    )
    if job.state is None:
        attributes += (
            _encode_attribute(0x12, "job-state", b"")
            + _encode_attribute(0x12, "job-state-reasons", b"")
            + _encode_text_attribute(
                0x41, "job-state-message", "Windows no longer reports the job; final disposition is unknown."
            )
        )
    else:
        attributes += _encode_enum_attribute("job-state", job.state) + _encode_text_attribute(
            0x44, "job-state-reasons", job.reason
        )
    if requested is not None and "job-description" in requested:
        requested = None
    return _selected(b"\x02" + attributes, requested)


def _job_phase(jobs: list[TrackedJob], which: str) -> list[TrackedJob]:
    if which == "all":
        return jobs
    if which == "completed":
        jobs.reverse()
    finished = which == "completed"
    return [job for job in jobs if (job.finished is not None) == finished]


@dataclass
class Operations:
    request: Request
    printer: str
    host: str
    jobs: JobRegistry
    spooler: DocumentSpooler
    limits: ResourceLimits

    def run(self) -> tuple[int, bytes]:
        operations = {
            2: self.print_job,
            4: self.validate_job,
            8: self.cancel_job,
            9: self.get_job_attributes,
            10: self.get_jobs,
            11: self.get_printer_attributes,
        }
        operation = operations.get(self.request.operation)
        if operation is None:
            raise IPPError(0x0501, f"Unsupported IPP operation 0x{self.request.operation:04X}")
        return operation()

    def validate_job(self) -> tuple[int, bytes]:
        validated = validate_job(self.request, self.printer)
        return (1 if validated.unsupported else 0), validated.unsupported

    def print_job(self) -> tuple[int, bytes]:
        validated = validate_job(self.request, self.printer)
        with self.jobs.submitting(self.printer, validated.name, validated.owner) as submission:
            spool_job(
                self.request.document,
                self.printer,
                self.spooler,
                limits=self.limits,
                progress=submission.progress,
                options=validated.options,
            )
        attributes = _job_attributes(submission.job, self.host)
        logger.info("Print-Job request %d created IPP job %d", self.request.id, submission.job.id)
        return (1 if validated.unsupported else 0), validated.unsupported + attributes

    def cancel_job(self) -> tuple[int, bytes]:
        identifier = self.request.job_target()
        self.jobs.cancel(identifier, self.printer)
        logger.info("Cancellation accepted for IPP job %d", identifier)
        return 0, b""

    def get_job_attributes(self) -> tuple[int, bytes]:
        identifier = self.request.job_target()
        job = self.jobs.get(identifier, self.printer)
        return 0, _job_attributes(job, self.host, self.request.requested_attributes())

    def get_jobs(self) -> tuple[int, bytes]:
        self.request.printer_target()
        which = self.request.text("which-jobs", default="not-completed")
        if which not in ("all", "completed", "not-completed"):
            field = self.request.fields["which-jobs"]
            raise IPPError(0x040B, "Unsupported which-jobs value", b"\x05" + encode_field("which-jobs", field.values))
        mine = self.request.boolean("my-jobs")
        owner = self.request.text("requesting-user-name", 0x42) if mine else None
        limit = self.request.integer("limit", default=self.limits.max_tracked_jobs)
        if limit <= 0:
            raise IPPError(0x0400, "Get-Jobs limit must be positive")
        jobs = self._matching_jobs(which, owner)[:limit]
        requested = self.request.requested_attributes()
        return 0, b"".join(_job_attributes(job, self.host, requested) for job in jobs)

    def _matching_jobs(self, which: str, owner: str | None) -> list[TrackedJob]:
        jobs = self.jobs.list(self.printer)
        if owner is not None:
            jobs = [job for job in jobs if job.owner == owner]
        return _job_phase(jobs, which)

    def get_printer_attributes(self) -> tuple[int, bytes]:
        self.request.printer_target()
        attributes = _build_printer_attributes(self.printer, self.host)
        requested = self.request.requested_attributes()
        if requested is not None and "printer-description" in requested:
            requested = None
        return 0, _selected(attributes, requested)


def _perform(
    raw: bytes, printer: str, host: str, jobs: JobRegistry, spooler: DocumentSpooler, limits: ResourceLimits
) -> tuple[int, bytes]:
    try:
        request = Request.parse(raw)
    except (ValueError, UnicodeError, struct.error) as error:
        if isinstance(error, IPPError):
            raise
        raise IPPError(0x0400, str(error)) from error
    return Operations(request, printer, host, jobs, spooler, limits).run()


_EXPECTED_ERRORS = {
    InvalidDocument: (0x0411, logging.WARNING, "document data cannot be decoded"),
    UnknownJob: (0x0406, logging.INFO, "unknown or expired job"),
    JobNotCancelable: (0x0405, logging.INFO, "job cannot be cancelled"),
    JobCapacityExceeded: (0x0507, logging.WARNING, "tracked-job metadata budget exhausted"),
    ResourceLimitExceeded: (0x0408, logging.WARNING, "print job exceeds its resource budget"),
}


def _operation_error(error: Exception, identifier: int) -> tuple[int, bytes]:
    for kind, (status, level, message) in _EXPECTED_ERRORS.items():
        if isinstance(error, kind):
            logger.log(level, "IPP request %d rejected: %s (%s)", identifier, message, error)
            return status, b""
    logger.exception("IPP request %d failed", identifier)
    return 0x0500, b""


def process_ipp(
    raw: bytes, printer: str, host: str, jobs: JobRegistry, spooler: DocumentSpooler, limits: ResourceLimits
) -> bytes:
    _, _, identifier, major, minor = parse_ipp_request(raw)
    try:
        status, attributes = _perform(raw, printer, host, jobs, spooler, limits)
    except IPPError as error:
        logger.warning("IPP request %d rejected: %s", identifier, error)
        status, attributes = error.status, error.unsupported
        if status == 0x0503:
            major, minor = 2, 0
    except Exception as error:
        status, attributes = _operation_error(error, identifier)
    return build_ipp_response(identifier, status, attributes, major, minor)
