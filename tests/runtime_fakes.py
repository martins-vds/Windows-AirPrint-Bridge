"""Blocking-server and Windows SCM substitutes with explicit lifecycle state."""

import threading
from collections.abc import Callable
from concurrent.futures import Future


def start_call(call: Callable[..., object], *arguments: object) -> Future[object]:
    result: Future[object] = Future()

    def invoke():
        try:
            result.set_result(call(*arguments))
        except (Exception, KeyboardInterrupt, SystemExit) as error:
            result.set_exception(error)

    threading.Thread(target=invoke, daemon=True).start()
    return result


class Server:
    def __init__(self, address, handler, limits, jobs, tls_context, worker_slots):
        self.address = address
        self.handler = handler
        self.limits = limits
        self.jobs = jobs
        self.tls_context = tls_context
        self.worker_slots = worker_slots
        self.started = threading.Event()
        self.stopped = threading.Event()
        self.stop = threading.Event()
        self.closed = False
        self.failure = None

    def serve_forever(self):
        self.started.set()
        try:
            if self.failure:
                raise self.failure
            self.stop.wait()
        finally:
            self.stopped.set()

    def shutdown(self):
        self.stop.set()
        assert self.stopped.wait(3), "Server did not stop"

    def server_close(self):
        self.closed = True


class Servers:
    def __init__(self):
        self.created = []
        self.bound = threading.Event()
        self.bind_error = None
        self.serve_error = None

    def __call__(self, address, handler, *, limits, jobs, tls_context=None, worker_slots=None):
        if self.bind_error:
            raise self.bind_error
        server = Server(address, handler, limits, jobs, tls_context, worker_slots)
        server.failure = self.serve_error
        self.created.append(server)
        self.bound.set()
        return server


class WindowsError(Exception):
    def __init__(self, code, message="Windows operation failed"):
        super().__init__(code, "ServiceControl", message)
        self.winerror = code


class SCM:
    def __init__(self):
        self.initialized = False
        self.hosted = None
        self.dispatched = False
        self.error = None
        self.commands = []
        self.class_strings = []
        self.messages = []
        self.statuses = []

    def Initialize(self):
        self.initialized = True

    def PrepareToHostSingle(self, service):
        assert self.initialized
        self.hosted = service

    def StartServiceCtrlDispatcher(self):
        assert self.hosted is not None
        self.dispatched = True
        if self.error:
            raise self.error

    def HandleCommandLine(self, service, serviceClassString=None):
        self.commands.append(service)
        self.class_strings.append(serviceClassString or f"{service.__module__}.{service.__name__}")

    def LogMsg(self, event_type, identifier, message):
        assert event_type == 4 and identifier == 0x40001002
        self.messages.append(message)
