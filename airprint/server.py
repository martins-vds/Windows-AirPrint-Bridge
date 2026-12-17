"""Bounded HTTP workers with shutdown ownership of every accepted connection."""

from __future__ import annotations

import socket
import sys
import threading
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn
from tempfile import TemporaryDirectory

from .limits import ResourceLimits
from .settings import logger
from .tracking import JobRegistry


def _disconnect(request: socket.socket) -> None:
    try:
        request.shutdown(socket.SHUT_RDWR)
    except OSError:
        logger.debug("HTTP connection already closed during shutdown", exc_info=True)
    finally:
        # makefile() defers socket.close(); detach to also wake Windows readers.
        descriptor = request.detach()
        if descriptor != -1:
            socket.close(descriptor)


class ThreadedIPPServer(ThreadingMixIn, HTTPServer):
    """Close readers at shutdown, then wait for already-started printing."""

    allow_reuse_address = True
    daemon_threads = False

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        bind_and_activate: bool = True,
        *,
        limits: ResourceLimits | None = None,
        jobs: JobRegistry | None = None,
    ):
        self.limits = limits or ResourceLimits()
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(self.limits.max_request_workers)
        self._requests: set[socket.socket] = set()
        self._printing: set[socket.socket] = set()
        self._closing = False
        self._cleanup = ExitStack()
        try:
            if jobs is None:
                directory = self._cleanup.enter_context(TemporaryDirectory(prefix="airprint_jobs_"))
                jobs = JobRegistry(Path(directory) / "jobs.sqlite3", self.limits)
            self.jobs = jobs
            super().__init__(server_address, RequestHandlerClass, bind_and_activate)
        except BaseException:
            self._cleanup.close()
            raise

    @property
    def stopping(self) -> bool:
        with self._lock:
            return self._closing

    def get_request(self):
        request, address = super().get_request()
        try:
            request.settimeout(self.limits.socket_timeout_seconds)
        except BaseException:
            request.close()
            logger.exception("Could not configure HTTP client socket %s", address)
            raise
        return request, address

    def _admit(self, request: socket.socket) -> bool:
        if not self._slots.acquire(blocking=False):
            return False
        with self._lock:
            if self._closing:
                self._slots.release()
                return False
            self._requests.add(request)
        return True

    def _reject(self, request: socket.socket) -> None:
        logger.warning("HTTP request rejected: worker limit reached or server stopping")
        try:
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        except OSError:
            logger.debug("Rejected HTTP client disconnected", exc_info=True)
        finally:
            self.shutdown_request(request)

    def process_request(self, request, client_address):
        if not self._admit(request):
            self._reject(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            self.shutdown_request(request)
            raise

    def _release(self, request: socket.socket) -> None:
        with self._lock:
            self._requests.discard(request)
        self._slots.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def handle_error(self, request, client_address):
        if self.stopping and isinstance(sys.exc_info()[1], OSError):
            logger.debug("HTTP client %s disconnected during shutdown", client_address, exc_info=True)
        else:
            logger.exception("HTTP request from %s failed", client_address)

    @contextmanager
    def printing(self, request: socket.socket) -> Iterator[bool]:
        with self._lock:
            accepted = not self._closing
            if accepted:
                self._printing.add(request)
        try:
            yield accepted
        finally:
            with self._lock:
                self._printing.discard(request)
                closing = self._closing
            if closing:
                _disconnect(request)

    def _close_readers(self) -> None:
        with self._lock:
            self._closing = True
            readers = self._requests - self._printing
        for request in readers:
            _disconnect(request)

    def shutdown(self):
        self._close_readers()
        super().shutdown()

    def server_close(self):
        self._close_readers()
        try:
            super().server_close()
        finally:
            self._cleanup.close()
