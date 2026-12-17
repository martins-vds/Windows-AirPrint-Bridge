"""Job-option interpretation and temporary-document lifetime."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .ipp import IPP_MEDIA_SIZES, extract_document_data, extract_ipp_job_attributes
from .limits import ResourceLimits
from .raster import convert_pwg_to_pdf, convert_urf_to_pdf, detect_file_type
from .settings import logger


class InvalidPrintJob(ValueError):
    """The IPP request has no printable document."""


class DocumentSpooler(Protocol):
    def __call__(
        self,
        file_path: str,
        printer_name: str,
        *,
        media_size_mm: tuple[float, float] | None,
        copies: int,
        color_mode: str | None,
        orientation_requested: int | None,
        job_name: str | None,
    ) -> None:
        pass


def _dimensions(attributes: dict[str, str]) -> tuple[float, float] | None:
    try:
        width = int(attributes["x-dimension"]) / 100.0
        height = int(attributes["y-dimension"]) / 100.0
    except KeyError:
        return None
    except ValueError:
        logger.warning("Invalid media-col dimensions: %s", attributes)
        return None
    if min(width, height) <= 0:
        logger.warning("Nonpositive media-col dimensions: %s", attributes)
        return None
    return width, height


def _media(attributes: dict[str, str]) -> tuple[float, float] | None:
    keyword = attributes.get("media")
    if keyword:
        size = IPP_MEDIA_SIZES.get(keyword)
        if size is None:
            logger.warning("Unknown IPP media keyword: %s", keyword)
        return size
    return _dimensions(attributes)


def _copies(attributes: dict[str, str]) -> int:
    try:
        return max(1, min(99, int(attributes.get("copies", "1"))))
    except ValueError:
        logger.warning("Invalid copies attribute; using one copy: %s", attributes["copies"])
        return 1


def _orientation(attributes: dict[str, str]) -> int | None:
    try:
        return int(attributes["orientation-requested"])
    except KeyError:
        return None
    except ValueError:
        logger.warning("Invalid orientation-requested: %s", attributes["orientation-requested"])
        return None


@dataclass(frozen=True)
class JobOptions:
    media_size_mm: tuple[float, float] | None
    copies: int
    color_mode: str | None
    orientation_requested: int | None
    job_name: str | None

    @classmethod
    def from_attributes(cls, attributes: dict[str, str]) -> JobOptions:
        return cls(
            _media(attributes),
            _copies(attributes),
            attributes.get("print-color-mode"),
            _orientation(attributes),
            attributes.get("job-name"),
        )


def _remove_document(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.warning("Could not remove temporary document %s", path, exc_info=True)


@contextmanager
def _document_file(data: bytes, limits: ResourceLimits) -> Iterator[str]:
    extension, _ = detect_file_type(data)
    paths: set[str] = set()
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=extension, prefix="airprint_") as document:
            paths.add(document.name)
            document.write(data)
        converter = {".urf": convert_urf_to_pdf, ".pwg": convert_pwg_to_pdf}.get(extension)
        spool_path = converter(document.name, limits=limits) if converter else document.name
        paths.add(spool_path)
        yield spool_path
    finally:
        for path in paths:
            _remove_document(path)


def spool_job(raw: bytes, printer_name: str, spool: DocumentSpooler, *, limits: ResourceLimits | None = None) -> None:
    document = extract_document_data(raw)
    if not document:
        raise InvalidPrintJob("No document data in Print-Job payload")
    options = JobOptions.from_attributes(extract_ipp_job_attributes(raw))
    with _document_file(document, limits or ResourceLimits()) as path:
        spool(
            path,
            printer_name,
            media_size_mm=options.media_size_mm,
            copies=options.copies,
            color_mode=options.color_mode,
            orientation_requested=options.orientation_requested,
            job_name=options.job_name,
        )
