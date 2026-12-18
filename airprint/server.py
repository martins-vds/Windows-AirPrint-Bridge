"""Bounded HTTP workers with shutdown ownership of every accepted connection."""

from __future__ import annotations

import socket
import ssl
import sys
import threading
import time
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
        tls_context: ssl.SSLContext | None = None,
        worker_slots: threading.BoundedSemaphore | None = None,
    ):
        self.started_at = int(time.time())
        self.address_family = socket.AF_INET6 if ":" in server_address[0] else socket.AF_INET
        self.tls_context = tls_context
        self._configure_workers(limits, worker_slots)
        self._cleanup = ExitStack()
        try:
            if jobs is None:
                directory = self._cleanup.enter_context(TemporaryDirectory(prefix="airprint_jobs_"))
                jobs = JobRegistry(Path(directory) / "jobs.sqlite3", self.limits)
                self._cleanup.callback(jobs.close)
            self.jobs = jobs
            super().__init__(server_address, RequestHandlerClass, bind_and_activate)
        except BaseException:
            self._cleanup.close()
            raise

    def _configure_workers(
        self, limits: ResourceLimits | None, worker_slots: threading.BoundedSemaphore | None
    ) -> None:
        self.limits = limits or ResourceLimits()
        self._lock = threading.Lock()
        self._slots = worker_slots or threading.BoundedSemaphore(self.limits.max_request_workers)
        self._requests: dict[socket.socket, socket.socket] = {}
        self._printing: set[socket.socket] = set()
        self._closing = False

    def server_bind(self) -> None:
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, int(not socket.has_dualstack_ipv6()))
        super().server_bind()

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
            self._requests[request] = request
        return True

    def _reject(self, request: socket.socket) -> None:
        logger.warning("HTTP request rejected: worker limit reached or server stopping")
        try:
            request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            request.shutdown(socket.SHUT_WR)
            # Closing an unread Winsock connection can reset the queued response.
            request.settimeout(min(0.1, self.limits.socket_timeout_seconds))
            request.recv(65536)
        except OSError:
            logger.debug("Rejected HTTP connection could not finish gracefully", exc_info=True)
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
            connection = self._requests.pop(request, request)
        try:
            if connection is not request:
                connection.close()
        finally:
            self._slots.release()

    def process_request_thread(self, request, client_address):
        original = request
        try:
            request = self._connection(request)
            if isinstance(request, ssl.SSLSocket):
                request.do_handshake()
            super().process_request_thread(request, client_address)
        except OSError:
            self.handle_error(request, client_address)
            self.shutdown_request(request)
        finally:
            self._release(original)

    def _connection(self, request: socket.socket) -> socket.socket:
        if self.tls_context is None or request.recv(1, socket.MSG_PEEK) != b"\x16":
            return request
        return self.upgrade_connection(request)

    def upgrade_connection(self, request: socket.socket) -> ssl.SSLSocket:
        with self._lock:
            if self._closing:
                raise ConnectionAbortedError("The IPPS server is stopping")
            if self.tls_context is None:
                raise OSError("TLS is not configured for this listener")
            if request not in self._requests:
                raise ConnectionAbortedError("The IPPS connection is no longer owned by this server")
            secure = self.tls_context.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
            self._requests[request] = secure
        return secure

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
            readers = set(self._requests.values()) - self._printing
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
