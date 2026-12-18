"""Bounded temporary ownership of documents awaiting a multi-operation job close."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .limits import ResourceLimits, check_budget
from .settings import logger
from .storage import private_directory


class StagingCapacityExceeded(RuntimeError):
    """Pending documents have exhausted the shared staging budget."""


@dataclass(frozen=True)
class PendingDocument:
    path: Path
    size: int
    password: bytes | None = field(default=None, repr=False)


class PendingDocuments:
    def __init__(self, path: Path, limits: ResourceLimits):
        self.path = path
        self.limits = limits
        self._lock = threading.RLock()
        self._documents: dict[int, PendingDocument] = {}
        self._bytes = 0
        private_directory(path)
        for entry in path.iterdir():
            if re.fullmatch(r"[1-9][0-9]*\.document", entry.name):
                entry.unlink()

    def put(self, identifier: int, data: bytes, password: bytes | None = None) -> None:
        check_budget(len(data), self.limits.max_request_bytes, "Pending document")
        with self._lock:
            if identifier in self._documents:
                raise ValueError("A document is already staged for this job")
            if self._bytes + len(data) > self.limits.max_staged_bytes:
                raise StagingCapacityExceeded("Pending-document staging budget exhausted")
            path = self.path / f"{identifier}.document"
            stream = path.open("xb")
            try:
                with stream as document:
                    document.write(data)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            self._documents[identifier] = PendingDocument(path, len(data), password)
            self._bytes += len(data)

    def get(self, identifier: int) -> PendingDocument | None:
        with self._lock:
            return self._documents.get(identifier)

    def release(self, identifier: int) -> None:
        with self._lock:
            document = self._documents.get(identifier)
            if document is None:
                return
            try:
                document.path.unlink(missing_ok=True)
            except OSError:
                logger.exception("Could not remove pending document for IPP job %d", identifier)
                return
            del self._documents[identifier]
            self._bytes -= document.size

    def close(self) -> None:
        with self._lock:
            for identifier in list(self._documents):
                self.release(identifier)
