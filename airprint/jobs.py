"""Validated job options and owned temporary-document staging."""

from __future__ import annotations

import json
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol, TypedDict

import pymupdf
from PIL import Image, UnidentifiedImageError

from .limits import ResourceLimitExceeded, ResourceLimits, check_budget
from .raster import convert_pwg_to_pdf, convert_urf_to_pdf, detect_file_type
from .settings import logger


class InvalidDocument(ValueError):
    """The submitted document cannot be decoded."""

    reason = "document-format-error"


class DocumentPasswordError(InvalidDocument):
    reason = "document-password-error"


class DocumentPermissionError(InvalidDocument):
    reason = "document-permission-error"


class JobCancelled(Exception):
    """Cancellation was acknowledged by the document producer."""


@dataclass(frozen=True)
class JobProgress:
    document_name: str
    started: Callable[[int], None]
    cancelled: threading.Event
    planned: Callable[[int], None] | None = None

    def check(self) -> None:
        if self.cancelled.is_set():
            raise JobCancelled("Print job cancelled")

    def plan(self, impressions: int) -> None:
        self.check()
        if self.planned is not None:
            self.planned(impressions)


class DocumentSpooler(Protocol):
    def __call__(
        self,
        file_path: str,
        printer_name: str,
        *,
        options: JobOptions,
        progress: JobProgress | None,
        document_password: bytes | None,
    ) -> int | None:
        pass


class _SavedOverride(TypedDict):
    pages: list[list[int]]
    color_mode: str
    document_numbers: list[list[int]]


class _SavedDocument(TypedDict, total=False):
    page_ranges: list[list[int]]
    overrides: list[_SavedOverride]


@dataclass(frozen=True)
class PageOverride:
    pages: tuple[tuple[int, int], ...]
    color_mode: str
    document_numbers: tuple[tuple[int, int], ...] = ((1, 1),)

    def applies(self, document: int, page: int) -> bool:
        return any(low <= document <= high for low, high in self.document_numbers) and any(
            low <= page <= high for low, high in self.pages
        )

    @classmethod
    def restore(cls, saved: _SavedOverride) -> PageOverride:
        return cls(
            tuple((low, high) for low, high in saved["pages"]),
            saved["color_mode"],
            tuple((low, high) for low, high in saved["document_numbers"]),
        )


@dataclass(frozen=True)
class DocumentOptions:
    page_ranges: tuple[tuple[int, int], ...] = ()
    overrides: tuple[PageOverride, ...] = ()

    @classmethod
    def restore(cls, saved: _SavedDocument) -> DocumentOptions:
        return cls(
            tuple((low, high) for low, high in saved.get("page_ranges", ())),
            tuple(PageOverride.restore(override) for override in saved.get("overrides", ())),
        )


@dataclass(frozen=True)
class JobOptions:
    media_size_mm: tuple[float, float] | None
    copies: int
    color_mode: str | None
    orientation_requested: int | None
    job_name: str | None
    sides: str | None = None
    resolution: tuple[int, int] | None = None
    media_source: int | None = None
    media_type: int | None = None
    document: DocumentOptions = DocumentOptions()
    accepted_template: str = ""

    def serialize(self, *, maximum: int) -> str:
        saved = json.dumps(asdict(self), ensure_ascii=True)
        check_budget(len(saved), maximum, "Job metadata")
        return saved

    @classmethod
    def restore(cls, saved: str) -> JobOptions:
        values = json.loads(saved)
        for name in ("media_size_mm", "resolution"):
            value = values[name]
            values[name] = tuple(value) if value is not None else None
        values["document"] = DocumentOptions.restore(values.get("document", {}))
        return cls(**values)


def _remove_document(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove temporary document %s", path, exc_info=True)


def _image_pdf(source: str, destination: str, limits: ResourceLimits) -> None:
    with Image.open(source) as image:
        check_budget(image.width * image.height * 3, limits.max_raster_bytes, "Decoded image")
    with pymupdf.open(source) as document:
        Path(destination).write_bytes(document.convert_to_pdf())


def _prepare_document(path: str, extension: str, limits: ResourceLimits, paths: set[str]) -> str:
    if extension in (".jpg", ".png"):
        with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf", prefix="airprint_") as converted:
            paths.add(converted.name)
        _image_pdf(path, converted.name, limits)
        return converted.name
    converter = {".urf": convert_urf_to_pdf, ".pwg": convert_pwg_to_pdf}.get(extension)
    return converter(path, limits=limits) if converter else path


@contextmanager
def _document_file(data: bytes, limits: ResourceLimits) -> Iterator[str]:
    extension, _ = detect_file_type(data)
    paths: set[str] = set()
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=extension, prefix="airprint_") as document:
            paths.add(document.name)
            document.write(data)
        spool_path = _prepare_document(document.name, extension, limits, paths)
        paths.add(spool_path)
        yield spool_path
    except Image.DecompressionBombError as error:
        raise ResourceLimitExceeded("Image exceeds the decoder's pixel-safety limit") from error
    except (pymupdf.FileDataError, UnidentifiedImageError) as error:
        raise InvalidDocument("Document data cannot be decoded") from error
    finally:
        for path in paths:
            _remove_document(path)


def spool_job(
    document: bytes,
    printer_name: str,
    spool: DocumentSpooler,
    *,
    limits: ResourceLimits | None = None,
    progress: JobProgress | None = None,
    options: JobOptions,
    document_password: bytes | None = None,
) -> None:
    with _document_file(document, limits or ResourceLimits()) as path:
        spool(
            path,
            printer_name,
            options=replace(options, job_name=progress.document_name) if progress else options,
            progress=progress,
            document_password=document_password,
        )
