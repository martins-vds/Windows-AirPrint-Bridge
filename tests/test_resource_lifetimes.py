"""Resource ownership through real sockets, images, files, and log handlers."""

import gc
import http.client
import io
import logging
import os
import socket
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pymupdf
import pytest
from PIL import Image

import airprint_bridge as bridge
from airprint.jobs import JobOptions, JobProgress, spool_job
from airprint.limits import ResourceLimitExceeded, ResourceLimits
from airprint.pending import PendingDocuments, StagingCapacityExceeded
from tests.test_ipp_behavior import _wire_attribute
from tests.test_ipp_behavior import client_packet as request_packet
from tests.test_ipp_behavior import pdf_document as pdf_document
from tests.test_raster_behavior import raster_file


@pytest.mark.parametrize("format", ["JPEG", "PNG"])
def test_decoded_image_documents_remain_private_until_spooling_and_are_removed_afterward(format):
    encoded = io.BytesIO()
    with Image.new("RGB", (12, 16), "red") as image:
        image.save(encoded, format=format)
    observed: list[Path] = []

    def spool(
        file_path: str,
        printer_name: str,
        *,
        options: JobOptions,
        progress: JobProgress | None,
        document_password: bytes | None,
    ) -> int:
        document = Path(file_path)
        observed.append(document)
        if os.name != "nt":
            assert document.stat().st_mode & 0o077 == 0
        with pymupdf.open(document) as decoded:
            assert len(decoded) == 1
            pixels = decoded[0].get_pixmap()
            red, green, blue = pixels.pixel(pixels.width // 2, pixels.height // 2)
            assert red > green and red > blue
        return 101

    spool_job(
        encoded.getvalue(),
        "Canon",
        spool,
        options=JobOptions((210, 297), 1, "color", 3, "Private image", "one-sided"),
    )
    assert len(observed) == 1 and not observed[0].exists()


@pytest.mark.parametrize("disposition", ["locked", "externally-removed"])
def test_staging_cleanup_preserves_capacity_until_the_file_is_gone_and_can_be_retried(
    tmp_path, pdf_document, monkeypatch, caplog, disposition
):
    staging = PendingDocuments(tmp_path / "pending", ResourceLimits(max_staged_bytes=len(pdf_document)))
    staging.put(1, pdf_document)
    held = staging.get(1)
    assert held is not None
    denied = [disposition == "locked"]
    unlink = Path.unlink

    def remove(path, missing_ok=False):
        if path == held.path and denied[0]:
            raise PermissionError(13, "Access is denied", str(path))
        return unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", remove)
    if disposition == "externally-removed":
        held.path.unlink()
    staging.release(1)
    if disposition == "locked":
        assert held.path.read_bytes() == pdf_document
        with pytest.raises(StagingCapacityExceeded, match="staging budget"):
            staging.put(2, pdf_document)
        assert any(
            record.levelname == "ERROR"
            and "pending" in record.getMessage().lower()
            and "1" in record.getMessage()
            and record.exc_info
            and isinstance(record.exc_info[1], PermissionError)
            for record in caplog.records
        )
        denied[0] = False
        staging.release(1)
    staging.put(2, pdf_document)
    next_document = staging.get(2)
    assert next_document is not None and next_document.path.read_bytes() == pdf_document
    staging.close()
    assert not held.path.exists() and not next_document.path.exists()


def test_staging_restart_removes_abandoned_documents_without_removing_unrelated_files(tmp_path, pdf_document):
    directory = tmp_path / "pending"
    abandoned = PendingDocuments(directory, ResourceLimits())
    abandoned.put(1, pdf_document)
    note = directory / "operator-note"
    note.write_text("Retain this note")
    del abandoned
    recovered = PendingDocuments(directory, ResourceLimits())
    recovered.put(1, pdf_document)
    current = recovered.get(1)
    assert current is not None and current.path.read_bytes() == pdf_document
    assert note.read_text() == "Retain this note"
    recovered.close()
    assert list(directory.iterdir()) == [note]


@pytest.fixture
def resource_servers(printer_system):
    running = []
    windows, _, _ = printer_system

    def start(spooler=None, *, observe_connection=None, before_finish=None, **options):
        workers = []

        class Handler(bridge.IPPRequestHandler):
            printer_name = "Canon"
            host_ip = "127.0.0.1"

            def handle(self):
                workers.append(threading.current_thread())
                if observe_connection is not None:
                    observe_connection(self.connection)
                try:
                    super().handle()
                finally:
                    if before_finish is not None:
                        before_finish()

        if spooler is not None:

            def submit(file_path, printer_name, *, progress, **options):
                identifier = windows.queue_job(printer_name, progress.document_name)
                progress.started(identifier)
                try:
                    spooler(file_path, printer_name, **options)
                except BaseException:
                    windows.jobs.pop(identifier, None)
                    raise
                windows.jobs[identifier]["Status"] = 0
                return identifier

            Handler.spooler = staticmethod(submit)
        server = bridge.ThreadedIPPServer(("127.0.0.1", 0), Handler, **options)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        running.append((server, thread, workers))
        return server

    yield start
    for server, thread, workers in reversed(running):
        if thread.is_alive():
            server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()
        for worker in workers:
            worker.join(timeout=3)
            assert not worker.is_alive()


def test_shutdown_closes_idle_persistent_connections(resource_servers):
    server = resource_servers()

    def stop():
        server.shutdown()
        server.server_close()

    with ThreadPoolExecutor(max_workers=1) as closer:
        with socket.create_connection(server.server_address, timeout=0.25) as client:
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            response = http.client.HTTPResponse(client)
            response.begin()
            assert response.status == 200
            response.read()
            closer.submit(stop).result(timeout=3)
            assert client.recv(1) == b""


def test_shutdown_finishes_spooling_before_closing_and_reclaims_the_document(resource_servers, tmp_path, pdf_document):
    started = threading.Event()
    release = threading.Event()
    stopped = threading.Event()
    closed = threading.Event()
    documents = []

    def spool(path, printer, **options):
        documents.append(Path(path))
        assert Path(path).read_bytes() == pdf_document
        started.set()
        assert release.wait(timeout=3)

    def stop():
        server.shutdown()
        stopped.set()
        server.server_close()
        closed.set()

    server = resource_servers(spool)
    host, port = server.server_address
    client = http.client.HTTPConnection(host, port, timeout=3)
    stopper = threading.Thread(target=stop)
    try:
        client.request("POST", "/ipp/print", body=request_packet(2, document=pdf_document))
        assert started.wait(timeout=3)
        stopper.start()
        assert stopped.wait(timeout=3)
        assert not closed.wait(timeout=0.05)
        release.set()
        response = client.getresponse()
        assert response.status == 200
        assert response.read()[2:4] == b"\x00\x00"
        assert closed.wait(timeout=3)
        assert all(not path.exists() for path in documents)
    finally:
        release.set()
        client.close()
        if stopper.ident is not None:
            stopper.join(timeout=3)
            assert not stopper.is_alive()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_raster_conversion_releases_native_pixels_without_waiting_for_cyclic_gc(tmp_path, monkeypatch, kind):
    allocated = []
    original = Image.frombytes

    def track(*args, **kwargs):
        image = original(*args, **kwargs)
        allocated.append(weakref.ref(image))
        return image

    header_size = 12 if kind == "URF" else 4
    source = tmp_path / f"pages.{kind.lower()}"
    source.write_bytes(raster_file(kind, count=2) + raster_file(kind)[header_size:])
    monkeypatch.setattr(Image, "frombytes", track)
    enabled = gc.isenabled()
    gc.disable()
    try:
        convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
        assert convert(str(source)) == str(source.with_suffix(".pdf"))
        assert allocated
        for reference in allocated:
            image = reference()
            if image is not None:
                with pytest.raises(ValueError, match="closed"):
                    image.getpixel((0, 0))
    finally:
        if enabled:
            gc.enable()
        gc.collect()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("existing", [False, True])
def test_failed_pdf_write_reclaims_partial_output_and_preserves_input(tmp_path, monkeypatch, caplog, kind, existing):
    def fail_after_header(image, output, *args, **kwargs):
        if hasattr(output, "write"):
            output.write(b"%PDF-partial")
        else:
            Path(output).write_bytes(b"%PDF-partial")
        raise OSError("Write failed after the PDF header")

    source = tmp_path / f"failed.{kind.lower()}"
    original = raster_file(kind)
    source.write_bytes(original)
    destination = source.with_suffix(".pdf")
    if existing:
        destination.write_bytes(b"previous PDF")
    monkeypatch.setattr(Image.Image, "save", fail_after_header)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert source.read_bytes() == original
    assert set(tmp_path.iterdir()) == ({source, destination} if existing else {source})
    if existing:
        assert destination.read_bytes() == b"previous PDF"
    assert any(
        record.levelno == logging.ERROR
        and kind.casefold() in record.getMessage().casefold()
        and str(source) in record.getMessage()
        and record.exc_info
        and isinstance(record.exc_info[1], OSError)
        and "Write failed after the PDF header" in str(record.exc_info[1])
        for record in caplog.records
    )


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
def test_upload_byte_budget_accepts_the_exact_boundary_and_rejects_excess(resource_servers, caplog, chunked, allowed):
    packet = request_packet(4)
    maximum = len(packet) if allowed else len(packet) - 1
    server = resource_servers(limits=ResourceLimits(max_request_bytes=maximum))
    host, port = server.server_address
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as client:
        body = iter([packet[:4], packet[4:]]) if chunked else packet
        client.request("POST", "/ipp/print", body=body, encode_chunked=chunked)
        response = client.getresponse()
        data = response.read()
        assert response.status == (200 if allowed else 413)
        if allowed:
            assert data[:8] == b"\x01\x01\x00\x00\x00\x00\x00\x2a"
        else:
            assert response.getheader("Connection") == "close"
            assert any(
                record.levelname == "WARNING"
                and "request" in record.getMessage().casefold()
                and "127.0.0.1" in record.getMessage()
                and str(maximum) in record.getMessage()
                for record in caplog.records
            )


@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_declared_body_is_rejected_without_waiting_for_the_body(resource_servers, chunked):
    server = resource_servers(limits=ResourceLimits(max_request_bytes=16))
    with socket.create_connection(server.server_address, timeout=3) as client:
        framing = b"Transfer-Encoding: chunked\r\n\r\n11\r\n" if chunked else b"Content-Length: 17\r\n\r\n"
        client.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\n" + framing)
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 413
        text = response.read().decode()
        assert "16 byte limit" in text and "17 bytes" in text


def test_malformed_upload_returns_a_correlated_ipp_error_closes_and_logs_its_cause(resource_servers, caplog):
    server = resource_servers()
    with socket.create_connection(server.server_address, timeout=3) as client:
        client.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nContent-Length: 3\r\n\r\nbad")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200
        assert response.read()[:8] == b"\x02\x00\x04\x00\x00\x00\x00\x00"
        assert client.recv(1) == b""
    assert any(
        "malformed" in record.getMessage().casefold()
        and "127.0.0.1" in record.getMessage()
        and record.exc_info
        and isinstance(record.exc_info[1], ValueError)
        and str(record.exc_info[1])
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "chunks",
    [
        b"0;" + b"x" * 65535,
        b"0\r\n" + (b"X:" + b"x" * 32763 + b"\r\n") * 2 + b"YYY",
    ],
)
def test_chunk_metadata_cannot_bypass_the_request_resource_budget(resource_servers, chunks):
    server = resource_servers()
    with socket.create_connection(server.server_address, timeout=3) as client:
        client.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n" + chunks)
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 413
        response.read()


def test_worker_capacity_returns_503_and_is_reusable_after_disconnect(resource_servers, caplog):
    server = resource_servers(limits=ResourceLimits.from_config({"max_request_workers": 1}))
    host, port = server.server_address
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as occupied:
        occupied.request("GET", "/")
        assert occupied.getresponse().read()
        with socket.create_connection((host, port), timeout=3) as rejected:
            response = http.client.HTTPResponse(rejected)
            response.begin()
            assert response.status == 503
            assert response.getheader("Connection") == "close"
            assert response.read() == b""
            with closing(http.client.HTTPConnection(host, port, timeout=1)) as next_rejection:
                next_rejection.request("GET", "/")
                response = next_rejection.getresponse()
                assert response.status == 503 and response.read() == b""
    deadline = time.monotonic() + 3
    while True:
        with closing(http.client.HTTPConnection(host, port, timeout=3)) as next_client:
            next_client.request("GET", "/")
            response = next_client.getresponse()
            response.read()
            if response.status == 200:
                break
            assert response.status == 503 and time.monotonic() < deadline
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)
    assert any(
        record.levelname == "WARNING"
        and "worker" in record.getMessage().lower()
        and "limit" in record.getMessage().lower()
        for record in caplog.records
    )
    assert any(
        "rejected" in record.getMessage().lower()
        and record.exc_info
        and isinstance(record.exc_info[1], TimeoutError)
        and record.exc_info[2] is not None
        for record in caplog.records
    )


def test_inactivity_timeout_reclaims_a_persistent_connection(resource_servers):
    server = resource_servers(limits=ResourceLimits.from_config({"socket_timeout_seconds": 0.05}))
    with socket.create_connection(server.server_address, timeout=3) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200
        response.read()
        assert client.recv(1) == b""


def test_shutdown_closes_an_incomplete_upload_without_waiting_for_inactivity(resource_servers):
    server = resource_servers()

    def stop():
        server.shutdown()
        server.server_close()

    with ThreadPoolExecutor(max_workers=1) as closer:
        with socket.create_connection(server.server_address, timeout=3) as client:
            client.sendall(
                b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\nExpect: 100-continue\r\n\r\n"
            )
            assert client.recv(4096) == b"HTTP/1.1 100 Continue\r\n\r\n"
            closer.submit(stop).result(timeout=3)
            assert client.recv(1) == b""


@pytest.mark.parametrize("kind", ["URF", "PWG"])
@pytest.mark.parametrize("maximum,accepted", [(2048, True), (2047, False), (31, False)])
def test_decoded_raster_budget_covers_all_pages_and_releases_prior_images(
    tmp_path, monkeypatch, caplog, kind, maximum, accepted
):
    allocated = []
    original = Image.frombytes

    def retain_image(*args, **kwargs):
        image = original(*args, **kwargs)
        allocated.append(image)
        return image

    source = tmp_path / f"budget.{kind.lower()}"
    header_size = 12 if kind == "URF" else 4
    source.write_bytes(raster_file(kind, count=2) + raster_file(kind)[header_size:])
    monkeypatch.setattr(Image, "frombytes", retain_image)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    limits = ResourceLimits(max_raster_bytes=maximum)
    if accepted:
        with pymupdf.open(convert(str(source), limits=limits)) as document:
            assert len(document) == 2
    else:
        with pytest.raises(ResourceLimitExceeded, match="Decoded raster"):
            convert(str(source), limits=limits)
        assert list(tmp_path.iterdir()) == [source]
        assert any(
            record.levelno == logging.WARNING
            and kind.casefold() in record.getMessage().casefold()
            and str(source) in record.getMessage()
            and record.exc_info
            and isinstance(record.exc_info[1], ResourceLimitExceeded)
            and record.exc_info[2] is not None
            for record in caplog.records
        )
    for image in allocated:
        with pytest.raises(ValueError, match="closed"):
            image.getpixel((0, 0))


def test_shutdown_releases_the_socket_even_while_handler_cleanup_is_pending(resource_servers):
    accepted: list[socket.socket] = []
    release = threading.Event()

    def finish():
        assert release.wait(timeout=3)

    server = resource_servers(observe_connection=accepted.append, before_finish=finish)
    try:
        with socket.create_connection(server.server_address, timeout=3) as client:
            client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            response = http.client.HTTPResponse(client)
            response.begin()
            assert response.status == 200
            response.read()
            server.shutdown()
            assert len(accepted) == 1
            assert accepted[0].fileno() == -1
    finally:
        release.set()


def test_finished_connections_are_not_retained_by_the_server(resource_servers):
    accepted = []

    def observe(connection):
        accepted.append((weakref.ref(connection), threading.current_thread()))

    server = resource_servers(observe_connection=observe)
    with socket.create_connection(server.server_address, timeout=3) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        response = http.client.HTTPResponse(client)
        response.begin()
        assert response.status == 200
        response.read()
    assert len(accepted) == 1
    reference, worker = accepted[0]
    worker.join(timeout=3)
    assert not worker.is_alive()
    # Joining the worker does not join the accept loop dispatching it.
    deadline = time.monotonic() + 3
    while reference() is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert reference() is None


def test_failed_worker_start_closes_the_socket_and_returns_capacity(resource_servers, monkeypatch, caplog):
    server = resource_servers(limits=ResourceLimits(max_request_workers=1))
    original = threading.Thread.start
    original_accept = server.get_request
    accepted = []
    fail = True

    def observe_accept():
        request, address = original_accept()
        accepted.append(request)
        return request, address

    def start(thread):
        nonlocal fail
        if fail:
            fail = False
            raise RuntimeError("Cannot create request thread")
        return original(thread)

    monkeypatch.setattr(server, "get_request", observe_accept)
    monkeypatch.setattr(threading.Thread, "start", start)
    with socket.create_connection(server.server_address, timeout=3) as failed_client:
        assert failed_client.recv(1) == b""
    host, port = server.server_address
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as client:
        client.request("GET", "/")
        response = client.getresponse()
        assert response.status == 200
        response.read()
    first = accepted.pop(0)
    assert first.fileno() == -1
    assert any(
        record.levelname == "ERROR"
        and "127.0.0.1" in record.getMessage()
        and record.exc_info
        and isinstance(record.exc_info[1], RuntimeError)
        and str(record.exc_info[1]) == "Cannot create request thread"
        for record in caplog.records
    )


@pytest.mark.parametrize("stopping", [False, True])
@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_request_failures_preserve_client_and_cause_without_hiding_unexpected_shutdown_errors(
    resource_servers, caplog, stopping, error_type
):
    failure = error_type("Request worker failed")

    def fail(connection):
        if stopping:
            server.shutdown()
        raise failure

    with caplog.at_level(logging.DEBUG):
        server = resource_servers(observe_connection=fail)
        with socket.create_connection(server.server_address, timeout=3) as client:
            assert client.recv(1) == b""
        server.shutdown()
        server.server_close()
    expected_level = logging.DEBUG if stopping and error_type is OSError else logging.ERROR
    assert any(
        record.levelno == expected_level
        and "http" in record.getMessage().casefold()
        and "127.0.0.1" in record.getMessage()
        and record.exc_info
        and record.exc_info[1] is failure
        and record.exc_info[2] is not None
        for record in caplog.records
    )


def test_socket_configuration_failure_closes_the_client_logs_the_cause_and_accepts_another(
    resource_servers, monkeypatch, caplog
):
    server = resource_servers()
    original = socket.socket.settimeout
    rejected: list[socket.socket] = []
    failure = OSError("Socket timeout configuration failed")

    def configure(connection, timeout):
        if (
            timeout == server.limits.socket_timeout_seconds
            and not rejected
            and connection is not server.socket
            and connection.getsockname() == server.server_address
        ):
            rejected.append(connection)
            raise failure
        return original(connection, timeout)

    monkeypatch.setattr(socket.socket, "settimeout", configure)
    with socket.create_connection(server.server_address, timeout=3) as client:
        assert client.recv(1) == b""
    host, port = server.server_address
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as next_client:
        next_client.request("GET", "/")
        response = next_client.getresponse()
        assert response.status == 200
        response.read()
    assert len(rejected) == 1 and rejected[0].fileno() == -1
    assert any(
        record.levelno == logging.ERROR
        and "socket" in record.getMessage().casefold()
        and "127.0.0.1" in record.getMessage()
        and record.exc_info
        and record.exc_info[1] is failure
        and record.exc_info[2] is not None
        for record in caplog.records
    )


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_direct_raster_conversion_honors_the_input_file_budget(tmp_path, kind):
    source = tmp_path / f"input.{kind.lower()}"
    source.write_bytes(raster_file(kind))
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    with pytest.raises(ResourceLimitExceeded, match="Raster input"):
        convert(str(source), limits=ResourceLimits(max_request_bytes=source.stat().st_size - 1))
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_decoded_job_over_budget_returns_ipp_entity_too_large_without_spooling(resource_servers, kind):
    printed = []

    def spool(path, printer, **options):
        printed.append(Path(path).read_bytes())

    server = resource_servers(spool, limits=ResourceLimits(max_raster_bytes=31))
    host, port = server.server_address
    with closing(http.client.HTTPConnection(host, port, timeout=3)) as client:
        mime = {"URF": "image/urf", "PWG": "image/pwg-raster"}[kind]
        client.request(
            "POST",
            "/ipp/print",
            body=request_packet(
                2, attributes=_wire_attribute("document-format", mime, 0x49), document=raster_file(kind)
            ),
        )
        response = client.getresponse()
        assert response.status == 200
        assert response.read()[:8] == b"\x01\x01\x04\x08\x00\x00\x00\x2a"
    assert printed == []


@pytest.mark.parametrize("kind,bits,color_space,operation", [("URF", 32, 1, "convert"), ("PWG", 8, 3, "invert")])
def test_native_color_conversion_failure_releases_the_source_pixels(
    tmp_path, monkeypatch, kind, bits, color_space, operation
):
    from PIL import ImageOps

    allocated = []
    original = Image.frombytes

    def retain_image(*args, **kwargs):
        image = original(*args, **kwargs)
        allocated.append(image)
        return image

    def allocation_failed(*args, **kwargs):
        raise MemoryError("Native color conversion allocation failed")

    source = tmp_path / f"allocation.{kind.lower()}"
    source.write_bytes(raster_file(kind, bits=bits, color_space=color_space))
    monkeypatch.setattr(Image, "frombytes", retain_image)
    owner = Image.Image if operation == "convert" else ImageOps
    monkeypatch.setattr(owner, operation, allocation_failed)
    convert = {"URF": bridge.convert_urf_to_pdf, "PWG": bridge.convert_pwg_to_pdf}[kind]
    assert convert(str(source)) == str(source)
    assert allocated
    for image in allocated:
        with pytest.raises(ValueError, match="closed"):
            image.getpixel((0, 0))
