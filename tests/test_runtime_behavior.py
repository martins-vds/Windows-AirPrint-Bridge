"""Lifecycle outcomes through console, service, and direct bridge entry points."""

import importlib
import runpy
import signal
import socket
import ssl
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from types import FrameType

import pytest
import pywintypes
import servicemanager
import win32event
import win32service
import win32serviceutil
import zeroconf

import airprint_bridge as bridge
from airprint import runtime
from tests.discovery_fakes import Discovery
from tests.ipp_wire import response_groups
from tests.runtime_fakes import SCM, Servers, WindowsError, start_call
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipps_transport import secure_post
from tests.test_printing_behavior import print_device as print_device


@pytest.fixture
def platform_runtime(printer_system, monkeypatch):
    discovery = Discovery()
    servers = Servers()
    scm = SCM()
    monkeypatch.setattr(zeroconf, "Zeroconf", discovery)
    monkeypatch.setattr(runtime, "ThreadedIPPServer", servers)
    monkeypatch.setattr(pywintypes, "error", WindowsError, raising=False)
    for name in ("Initialize", "PrepareToHostSingle", "StartServiceCtrlDispatcher", "LogMsg"):
        monkeypatch.setattr(servicemanager, name, getattr(scm, name), raising=False)
    monkeypatch.setattr(servicemanager, "EVENTLOG_INFORMATION_TYPE", 4, raising=False)
    monkeypatch.setattr(servicemanager, "PYS_SERVICE_STARTED", 0x40001002, raising=False)
    monkeypatch.setattr(win32serviceutil, "HandleCommandLine", scm.HandleCommandLine, raising=False)
    yield servers, discovery, scm
    assert not discovery.services
    assert all(connection.closed for connection in discovery.connections)
    assert all(server.closed for server in servers.created)


def test_bridge_starts_and_stops_server_and_both_advertisements(platform_runtime, caplog):
    servers, discovery, _ = platform_runtime
    stop = threading.Event()
    running = start_call(runtime.main, stop)
    try:
        assert servers.bound.wait(1)
        server = servers.created[0]
        assert server.started.wait(1)
        assert server.address == ("0.0.0.0", 631)
        assert server.handler.printer_name == "Canon"
        assert {info.type for info in discovery.services} == {
            "_ipp._tcp.local.",
            "_universal._sub._ipp._tcp.local.",
            "_print._sub._ipp._tcp.local.",
            "_ipps._tcp.local.",
            "_universal._sub._ipps._tcp.local.",
            "_print._sub._ipps._tcp.local.",
        }
        assert all(info.parsed_addresses() == [server.handler.host_ip] for info in discovery.services)
        assert all(
            info.port == server.address[1] and info.properties[b"product"] == b"(Canon)" for info in discovery.services
        )
        assert not running.done()
    finally:
        stop.set()
    running.result(timeout=1)
    assert server.stopped.is_set()
    messages = [message.casefold() for message in caplog.messages]
    assert any("listening" in message and "0.0.0.0:631" in message for message in messages)
    assert any("shut" in message and "clean" in message for message in messages)


def test_runtime_publishes_endpoints_that_answer_verified_ipps_and_plain_ipp(print_device, monkeypatch):
    _, _, _, config = print_device
    discovery = Discovery()
    stop = threading.Event()
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    listener = runtime.ThreadedIPPServer

    def loopback_listener(address, handler, **options):
        return listener(("127.0.0.1", address[1]), handler, **options)

    monkeypatch.setattr(runtime, "ThreadedIPPServer", loopback_listener)
    monkeypatch.setattr(runtime, "IPP_PORT", port)
    monkeypatch.setattr(runtime, "get_local_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(zeroconf, "Zeroconf", discovery)
    running = start_call(runtime.main, stop)
    try:
        assert discovery.ready.wait(3)
        trusted = ssl.create_default_context(cafile=str(config.with_name("airprint-tls") / "certificate.pem"))
        header, attributes = secure_post(("127.0.0.1", port), trusted, packet(11))
        assert header[2] == 0
        assert set(attributes[4]["printer-uri-supported"][1]) == {
            f"ipp://127.0.0.1:{port}/ipp/print",
            f"ipps://127.0.0.1:{port}/ipp/print",
        }
        assert response_groups(_post(("127.0.0.1", port), packet(11)))[0][2] == 0
        services = {info.type: info for info in discovery.services}
        assert set(services) == {
            "_ipp._tcp.local.",
            "_universal._sub._ipp._tcp.local.",
            "_print._sub._ipp._tcp.local.",
            "_ipps._tcp.local.",
            "_universal._sub._ipps._tcp.local.",
            "_print._sub._ipps._tcp.local.",
        }
        for kind, info in services.items():
            assert info.port == port and info.parsed_addresses() == ["127.0.0.1"]
            assert info.properties[b"TLS"] == b"1.2"
            scheme = "https" if "_ipps." in kind else "http"
            assert info.properties[b"adminurl"] == f"{scheme}://127.0.0.1:{port}/".encode()
    finally:
        stop.set()
        running.result(timeout=3)
    assert not discovery.services
    assert all(connection.closed for connection in discovery.connections)


def test_bind_failure_leaves_no_live_discovery_or_server(platform_runtime):
    servers, _, _ = platform_runtime
    servers.bind_error = OSError("Address already in use")
    with pytest.raises(OSError, match="Address already in use"):
        start_call(runtime.main, threading.Event()).result(timeout=1)


def test_discovery_startup_failure_closes_bound_server(platform_runtime):
    servers, discovery, _ = platform_runtime
    discovery.fail_register.add("_ipp._tcp.local.")
    with pytest.raises(OSError, match="Registration failed"):
        start_call(runtime.main, threading.Event()).result(timeout=1)
    assert not servers.created[0].started.is_set()


def test_server_thread_failure_is_reported_and_propagated(platform_runtime, caplog):
    servers, _, _ = platform_runtime
    servers.serve_error = OSError("Listening socket failed")
    with pytest.raises(OSError, match="Listening socket failed"):
        start_call(runtime.main, threading.Event()).result(timeout=1)
    assert "ipp server failed" in caplog.text.casefold()


def test_no_printer_aborts_explicitly_before_waiting(platform_runtime, printer_system, caplog):
    printer_system[0].printers.clear()
    with pytest.raises(SystemExit) as error:
        start_call(runtime.main, threading.Event()).result(timeout=1)
    assert error.value.code == 1
    assert "no default printer" in caplog.text.casefold()


@pytest.mark.parametrize("failure", [RuntimeError("Worker failed"), SystemExit(3), KeyboardInterrupt()])
def test_background_calls_preserve_errors_and_process_control_exceptions(failure):
    def fail():
        raise failure

    with pytest.raises(type(failure)) as caught:
        start_call(fail).result(timeout=1)
    assert caught.value is failure


def test_keyboard_interrupt_cleans_up_like_normal_shutdown(platform_runtime, caplog):
    class InterruptedEvent(threading.Event):
        def wait(self, timeout=None):
            raise KeyboardInterrupt

    start_call(runtime.main, InterruptedEvent()).result(timeout=1)
    assert any("keyboardinterrupt" in message.casefold() for message in caplog.messages)


def test_stopping_service_stops_bridge_and_reports_stop_pending(platform_runtime, monkeypatch):
    servers, _, scm = platform_runtime

    def initialize(service, arguments):
        assert arguments == ["AirPrintBridge"]
        service.framework_initialized = True

    def status(service, state):
        assert service.framework_initialized
        scm.statuses.append(state)

    def create_event(security, manual_reset, initial, name):
        assert security is None and manual_reset == 0 and initial == 0 and name is None
        return threading.Event()

    monkeypatch.setattr(win32serviceutil.ServiceFramework, "__init__", initialize)
    monkeypatch.setattr(win32serviceutil.ServiceFramework, "ReportServiceStatus", status, raising=False)
    monkeypatch.setattr(win32event, "CreateEvent", create_event, raising=False)
    monkeypatch.setattr(win32event, "SetEvent", lambda event: event.set(), raising=False)
    monkeypatch.setattr(win32service, "SERVICE_STOP_PENDING", 3, raising=False)
    service = runtime.AirPrintBridgeService(["AirPrintBridge"])
    running = start_call(service.SvcDoRun)
    try:
        assert servers.bound.wait(1)
        assert servers.created[0].started.wait(1)
    finally:
        service.SvcStop()
    running.result(timeout=1)
    assert service.shutdown_event.is_set() and service.hWaitStop.is_set()
    assert scm.statuses == [3]
    assert scm.messages == [("AirPrintBridge", "")]


def test_no_arguments_uses_scm_dispatcher(platform_runtime, monkeypatch):
    _, _, scm = platform_runtime
    monkeypatch.setattr(sys, "argv", ["AirPrintBridge.exe"])
    start_call(runtime.run).result(timeout=1)
    assert scm.initialized and scm.dispatched
    assert scm.hosted is runtime.AirPrintBridgeService


@pytest.mark.parametrize("command", ["install", "start", "stop", "remove"])
def test_service_commands_reach_pywin32_command_handler(platform_runtime, monkeypatch, command):
    _, _, scm = platform_runtime
    monkeypatch.setattr(sys, "argv", ["AirPrintBridge.exe", command])
    start_call(runtime.run).result(timeout=1)
    assert scm.commands == [runtime.AirPrintBridgeService]
    assert not scm.dispatched
    filename, class_name = scm.class_strings[0].rsplit(".", 1)
    path = Path(filename + ".py")
    assert path.is_absolute()
    assert path.resolve() == Path(bridge.__file__).resolve()
    assert runpy.run_path(str(path), run_name="scm_loader")[class_name] is runtime.AirPrintBridgeService


def test_frozen_service_registration_uses_an_importable_embedded_module(platform_runtime, monkeypatch):
    _, _, scm = platform_runtime
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["AirPrintBridge.exe", "install"])
    start_call(runtime.run).result(timeout=1)
    module, class_name = scm.class_strings[0].rsplit(".", 1)
    assert getattr(importlib.import_module(module), class_name) is runtime.AirPrintBridgeService


def test_unexpected_scm_errors_do_not_start_interactive_mode(platform_runtime, monkeypatch):
    _, _, scm = platform_runtime
    scm.error = WindowsError(5)
    monkeypatch.setattr(sys, "argv", ["AirPrintBridge.exe"])
    with pytest.raises(WindowsError) as error:
        start_call(runtime.run).result(timeout=1)
    assert error.value.winerror == 5


@pytest.mark.parametrize("mode", ["debug", "scm-fallback"])
@pytest.mark.parametrize("signal_name", ["SIGINT", "SIGTERM", "SIGBREAK"])
def test_console_signals_stop_bridge_and_restore_handlers(platform_runtime, monkeypatch, capsys, mode, signal_name):
    servers, _, scm = platform_runtime
    handlers = {2: signal.SIG_DFL, 15: signal.SIG_DFL, 21: signal.SIG_DFL}
    original = handlers.copy()
    monkeypatch.setattr(signal, "SIGBREAK", 21, raising=False)

    def register(number, handler):
        previous = handlers[number]
        handlers[number] = handler
        return previous

    monkeypatch.setattr(signal, "signal", register)
    arguments = ["AirPrintBridge.exe", "debug"] if mode == "debug" else ["AirPrintBridge.exe"]
    monkeypatch.setattr(sys, "argv", arguments)
    scm.error = WindowsError(1063)
    running = start_call(runtime.run)
    try:
        assert servers.bound.wait(1)
        assert servers.created[0].started.wait(1)
    finally:
        handler = handlers[getattr(signal, signal_name)]
        assert callable(handler)
        handler(getattr(signal, signal_name), None)
    running.result(timeout=1)
    assert handlers == original
    if mode == "scm-fallback":
        message = capsys.readouterr().out.casefold()
        assert "interactiv" in message and "service control manager" in message


def test_platform_without_sigbreak_can_still_run_interactively(platform_runtime, monkeypatch):
    monkeypatch.delattr(signal, "SIGBREAK", raising=False)
    monkeypatch.setattr(sys, "argv", ["AirPrintBridge.exe", "debug"])
    handlers: dict[int, Callable[[int, FrameType | None], None] | signal.Handlers | None] = {}

    def register(number, handler):
        previous = handlers.get(number, signal.SIG_DFL)
        handlers[number] = handler
        if callable(handler):
            handler(number, None)
        return previous

    monkeypatch.setattr(signal, "signal", register)
    start_call(runtime.run).result(timeout=1)
