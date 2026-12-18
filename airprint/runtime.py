"""Bridge lifecycle, Windows SCM integration, and interactive shutdown."""

from __future__ import annotations

import signal
import socket
import sys
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pywintypes
import servicemanager
import win32event
import win32service
import win32serviceutil

from .discovery import MDNSAdvertiser, get_local_ip
from .http import IPPRequestHandler, ThreadedIPPServer
from .identification import Identification
from .limits import ResourceLimits
from .network import interface_addresses, mdns_hostname, server_bindings
from .printers import get_default_printer
from .settings import IPP_PORT, configure_logging, job_state_path, load_config, logger
from .tls import server_context
from .tracking import JobRegistry


def _serve(server: ThreadedIPPServer, stop: threading.Event, errors: list[Exception]) -> None:
    try:
        server.serve_forever()
    except Exception as error:
        logger.exception("IPP server failed")
        errors.append(error)
    finally:
        stop.set()


@contextmanager
def _running_server(server: ThreadedIPPServer, stop: threading.Event):
    errors: list[Exception] = []
    thread = threading.Thread(target=_serve, args=(server, stop, errors), daemon=True)
    thread.start()
    try:
        yield
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join()
    if errors:
        raise errors[0]


def main(shutdown_event: threading.Event) -> None:
    config = load_config()
    limits = ResourceLimits.from_config(config)
    configure_logging(limits)
    address = get_local_ip()
    addresses = interface_addresses(address)
    identification_provider = Identification.from_config(config)
    printer = get_default_printer()
    if not printer:
        logger.critical("No default printer configured; aborting")
        raise SystemExit(1)

    class ConfiguredHandler(IPPRequestHandler):
        printer_name = printer
        host_ip = mdns_hostname(socket.gethostname())
        identification = identification_provider

    with ExitStack() as cleanup:
        jobs = JobRegistry(job_state_path(), limits)
        cleanup.callback(jobs.close)
        context = server_context(config, address, addresses=addresses)
        worker_slots = threading.BoundedSemaphore(limits.max_request_workers)
        servers = []
        for binding in server_bindings(addresses):
            server = ThreadedIPPServer(
                (binding, IPP_PORT),
                ConfiguredHandler,
                limits=limits,
                jobs=jobs,
                tls_context=context,
                worker_slots=worker_slots,
            )
            cleanup.callback(server.server_close)
            servers.append(server)
            logger.info("IPP server listening on %s:%d", binding, IPP_PORT)
        advertiser = MDNSAdvertiser(printer, address, IPP_PORT, tls_enabled=True, addresses=addresses)
        cleanup.callback(advertiser.unregister)
        advertiser.register()
        secure_advertiser = MDNSAdvertiser(printer, address, IPP_PORT, secure=True, addresses=addresses)
        cleanup.callback(secure_advertiser.unregister)
        secure_advertiser.register()
        with ExitStack() as running:
            for server in servers:
                running.enter_context(_running_server(server, shutdown_event))
            try:
                shutdown_event.wait()
            except KeyboardInterrupt:
                logger.info("KeyboardInterrupt; shutting down")
    logger.info("AirPrint Bridge shut down cleanly")


class AirPrintBridgeService(win32serviceutil.ServiceFramework):
    _svc_name_ = "AirPrintBridge"
    _svc_display_name_ = "AirPrint Bridge Service"
    _svc_description_ = "Advertises local printers to Apple devices via mDNS and IPP."

    def __init__(self, args):
        win32serviceutil.ServiceFramework.__init__(self, args)
        self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
        self.shutdown_event = threading.Event()

    def SvcStop(self):
        self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING)
        win32event.SetEvent(self.hWaitStop)
        self.shutdown_event.set()

    def SvcDoRun(self):
        servicemanager.LogMsg(
            servicemanager.EVENTLOG_INFORMATION_TYPE, servicemanager.PYS_SERVICE_STARTED, (self._svc_name_, "")
        )
        main(self.shutdown_event)


def _run_interactive() -> None:
    shutdown_event = threading.Event()

    def on_signal(signum=None, frame=None):
        shutdown_event.set()

    with ExitStack() as restore:
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            number = getattr(signal, name, None)
            if number is not None:
                previous = signal.signal(number, on_signal)
                restore.callback(signal.signal, number, previous)
        main(shutdown_event)


def _run_scm() -> None:
    try:
        servicemanager.Initialize()
        servicemanager.PrepareToHostSingle(AirPrintBridgeService)
        servicemanager.StartServiceCtrlDispatcher()
    except pywintypes.error as error:
        if error.winerror != 1063:
            raise
        print("Running interactively (not started by Service Control Manager)...")
        _run_interactive()


def _service_class_string() -> str:
    if getattr(sys, "frozen", False):
        module = AirPrintBridgeService.__module__
    else:
        module = str(Path(__file__).resolve().parents[1] / "airprint_bridge")
    return f"{module}.{AirPrintBridgeService.__name__}"


def run() -> None:
    arguments = sys.argv[1:]
    if not arguments:
        _run_scm()
    elif arguments[0] == "debug":
        _run_interactive()
    else:
        win32serviceutil.HandleCommandLine(AirPrintBridgeService, serviceClassString=_service_class_string())
