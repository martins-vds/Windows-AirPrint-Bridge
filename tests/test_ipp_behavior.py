"""IPP wire-contract tests that remain valid when implementation files move."""

import errno
import http.client
import socket
import struct
import tempfile
import threading
from html.parser import HTMLParser
from pathlib import Path

import pymupdf
import pytest

import airprint_bridge as bridge
from airprint.ipp import AttributeReader
from tests.ipp_wire import response_groups


@pytest.fixture
def request_finished():
    return threading.Event()


@pytest.fixture
def endpoint(request_finished):
    class ConfiguredHandler(bridge.IPPRequestHandler):
        printer_name = '<Canon & "Office">'
        host_ip = "127.0.0.1"

        def finish(self):
            try:
                super().finish()
            finally:
                request_finished.set()

    server = bridge.ThreadedIPPServer(("127.0.0.1", 0), ConfiguredHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert not thread.is_alive()


def request_packet(operation, version=(1, 1), request_id=42, attributes=b"", document=b""):
    return struct.pack("!BBHi", *version, operation, request_id) + b"\x01" + attributes + b"\x03" + document


def test_header_parsing_accepts_a_header_without_requiring_the_attribute_body():
    header = b"\x01\x01\x00\x04\x00\x00\x00\x7b"
    assert bridge.parse_ipp_request(header) == (0x0101, 4, 123, 1, 1)


def test_response_encoding_supports_signed_image_shifts_and_multiple_collection_values():
    _, printer_groups = response_groups(
        bridge.build_ipp_response(
            123, 0, b"\x04" + bridge._encode_range_attribute("x-image-shift-supported", -250, 250)
        )
    )
    assert printer_groups[4]["x-image-shift-supported"] == (0x33, [(-250, 250)])
    attributes = (
        b"\x02"
        + bridge._encode_integer_attribute("x-image-shift", -150)
        + bridge._encode_beg_collection("overrides")
        + bridge._encode_member_integer("x-image-shift", -150)
        + bridge._encode_end_collection()
        + bridge._encode_beg_collection()
        + bridge._encode_member_integer("x-image-shift", 250)
        + bridge._encode_end_collection()
    )
    header, groups = response_groups(bridge.build_ipp_response(123, 0, attributes))
    assert header == (2, 0, 0, 123)
    assert groups[2] == {
        "x-image-shift": (0x21, [-150]),
        "overrides": (0x34, [{"x-image-shift": (0x21, -150)}, {"x-image-shift": (0x21, 250)}]),
    }


@pytest.mark.parametrize("group", [0x05, 0x0F])
def test_unsupported_values_do_not_hide_the_following_attribute(group):
    attributes = bytes([group]) + _wire_attribute("unknown-format", "", 0x10)
    attributes += _wire_attribute("copies", 3)
    reader = AttributeReader(bridge.build_ipp_response(123, 0x040B, attributes))
    values = {attribute.name: (attribute.tag, attribute.value) for attribute in reader}
    assert values["unknown-format"] == (0x10, b"")
    assert values["copies"] == (0x21, b"\x00\x00\x00\x03")


@pytest.mark.parametrize("tail", [b"\x03document", b"\x42\x00"])
def test_an_exhausted_attribute_reader_stays_exhausted_after_end_or_truncation(tail):
    reader = AttributeReader(b"\x01\x01\x00\x04\x00\x00\x00\x2a\x01" + tail)
    assert list(reader) == []
    assert list(reader) == []


@pytest.mark.parametrize(
    "attributes,expected",
    [
        (b"\x42\x00\x08job-name\x00\x05caf\xffx", {"job-name": "caf\ufffdx"}),
        (b"\x42\x00\x02\xc3\xa9\x00\x02ok", {"\ufffd\ufffd": "ok"}),
        (
            b"\x34\x00\x09media-col\x00\x00"
            b"\x4a\x00\x00\x00\x02\xc3\xa9"
            b"\x21\x00\x00\x00\x04\x00\x00\x00\x01"
            b"\x37\x00\x00\x00\x00",
            {"\ufffd\ufffd": "1"},
        ),
    ],
)
def test_invalid_text_bytes_are_replaced_without_preventing_other_job_options(attributes, expected):
    attributes += _wire_attribute("copies", 3)
    options = bridge.extract_ipp_job_attributes(request_packet(2, attributes=attributes))
    assert options == {**expected, "copies": "3"}


def test_explicit_media_takes_priority_over_a_paper_size_in_the_job_title():
    attributes = _wire_attribute("media", "iso_a6_105x148mm")
    attributes += _wire_attribute("job-name", "iso_a4_210x297mm photo", 0x42)
    options = bridge.extract_ipp_job_attributes(request_packet(2, attributes=attributes))
    assert options["media"] == "iso_a6_105x148mm"
    assert options["job-name"] == "iso_a4_210x297mm photo"


@pytest.mark.parametrize("operation", [0x0004, 0x0008, 0x000A])
@pytest.mark.parametrize("chunked", [False, True])
def test_nonprinting_operations_echo_version_and_request_id(endpoint: tuple[str, int], caplog, operation, chunked):
    packet = request_packet(operation)
    body = iter([packet[:4], packet[4:]]) if chunked else packet
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request("POST", "/ipp/print", body=body, encode_chunked=chunked)
        response = connection.getresponse()
        data = response.read()
        assert response.status == 200
        assert response.getheader("Content-Type") == "application/ipp"
        length = response.getheader("Content-Length")
        assert length is not None and int(length) == len(data)
        assert data[:8] == b"\x01\x01\x00\x00\x00\x00\x00\x2a"
        assert b"attributes-charset\x00\x05utf-8" in data
        assert b"attributes-natural-language\x00\x05en-us" in data
        assert data[-1:] == b"\x03"
    finally:
        connection.close()
    assert any(
        "127.0.0.1" in message and "post" in message.casefold() and "200" in message for message in caplog.messages
    )


@pytest.mark.parametrize("packet,operation", [(b"", None), (b"\x01\x01", None), (request_packet(0x7FFF), 0x7FFF)])
def test_bad_requests_return_ipp_bad_request_not_http_failure(endpoint: tuple[str, int], caplog, packet, operation):
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request("POST", "/ipp/print", body=packet)
        response = connection.getresponse()
        data = response.read()
        assert response.status == 200
        assert struct.unpack("!H", data[2:4])[0] == 0x0400
    finally:
        connection.close()
    if operation is not None:
        assert any(
            "unsupported" in message.casefold() and ("7fff" in message.casefold() or "32767" in message)
            for message in caplog.messages
        )


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str):
        self.parts.append(data)


def test_status_page_escapes_the_printer_name(endpoint: tuple[str, int]):
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        text = response.read().decode()
        assert response.status == 200
        assert response.headers.get_content_type() == "text/html"
        assert response.headers.get_content_charset() == "utf-8"
        assert "&lt;Canon &amp; &quot;Office&quot;&gt;" in text
        assert '<Canon & "Office">' not in text
        visible = VisibleText()
        visible.feed(text)
        visible_text = " ".join(" ".join(visible.parts).split())
        assert visible_text == 'AirPrint Bridge Printer: <Canon & "Office"> IPP endpoint: POST /ipp/print'
    finally:
        connection.close()


def test_document_delimiter_inside_attribute_value_is_not_a_document_boundary():
    attribute = b"\x42\x00\x08job-name\x00\x03a\x03b"
    raw = request_packet(2, attributes=attribute, document=b"%PDF-real-document")
    assert bridge.extract_document_data(raw) == b"%PDF-real-document"


def test_truncated_attribute_does_not_invent_a_document_boundary():
    raw = b"\x01\x01\x00\x02\x00\x00\x00\x2a\x01\x42\x00\x20fake\x03document"
    assert bridge.extract_document_data(raw) == b""


def test_job_options_are_decoded_from_wire_values():
    attributes = (
        b"\x44\x00\x05media\x00\x10iso_a4_210x297mm"
        b"\x21\x00\x06copies\x00\x04\x00\x00\x00\x03"
        b"\x23\x00\x15orientation-requested\x00\x04\x00\x00\x00\x05"
        b"\x44\x00\x10print-color-mode\x00\x0amonochrome"
    )
    options = bridge.extract_ipp_job_attributes(request_packet(2, attributes=attributes))
    assert options == {
        "media": "iso_a4_210x297mm",
        "copies": "3",
        "orientation-requested": "5",
        "print-color-mode": "monochrome",
    }


def test_media_collection_members_and_utf8_job_names():
    attributes = (
        b"\x42\x00\x08job-name\x00\x05caf\xc3\xa9"
        b"\x34\x00\x09media-col\x00\x00"
        b"\x4a\x00\x00\x00\x0fmedia-size-name"
        b"\x44\x00\x00\x00\x12na_letter_8.5x11in"
        b"\x4a\x00\x00\x00\x0bx-dimension"
        b"\x21\x00\x00\x00\x04\x00\x00\x54\x56"
        b"\x37\x00\x00\x00\x00"
    )
    options = bridge.extract_ipp_job_attributes(request_packet(2, attributes=attributes, document=b"%PDF"))
    assert options == {"job-name": "caf\u00e9", "media": "na_letter_8.5x11in", "x-dimension": "21590"}


@pytest.mark.parametrize(
    "fragment",
    [b"\x42", b"\x42\x00", b"\x42\x00\x04ab", b"\x42\x00\x01x", b"\x42\x00\x01x\x00", b"\x42\x00\x01x\x00\x04a\x03"],
)
def test_incomplete_attribute_fields_do_not_become_document_data(fragment):
    packet = b"\x01\x01\x00\x02\x00\x00\x00\x2a\x01" + fragment
    assert bridge.extract_document_data(packet) == b""
    assert bridge.extract_ipp_job_attributes(packet) == {}


def test_legacy_media_discovery_cannot_read_the_document():
    raw = request_packet(2, document=b"iso_a4_210x297mm")
    assert bridge.extract_ipp_job_attributes(raw) == {}
    raw = request_packet(2, attributes=b"\x30\x00\x01x\x00\x10iso_a4_210x297mm")
    assert bridge.extract_ipp_job_attributes(raw) == {"media": "iso_a4_210x297mm"}


def test_invalid_integer_length_and_unnamed_values_are_ignored():
    attributes = b"\x21\x00\x06copies\x00\x01\x02\x44\x00\x00\x00\x04text"
    assert bridge.extract_ipp_job_attributes(request_packet(2, attributes=attributes)) == {}


def _post(endpoint: tuple[str, int], packet):
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request("POST", "/ipp/print", body=packet)
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == "application/ipp"
        data = response.read()
        length = response.getheader("Content-Length")
        assert length is not None and int(length) == len(data)
        return data
    finally:
        connection.close()


def _wire_attribute(name, value, tag=None):
    name_bytes = name.encode("ascii")
    if isinstance(value, int):
        raw = struct.pack("!i", value)
        tag = tag or (0x23 if name == "orientation-requested" else 0x21)
    else:
        raw = value.encode("utf-8")
        tag = tag or 0x44
    return bytes([tag]) + struct.pack("!H", len(name_bytes)) + name_bytes + struct.pack("!H", len(raw)) + raw


@pytest.fixture
def pdf_document():
    with pymupdf.open() as document:
        page = document.new_page(width=144, height=216)
        page.insert_text((20, 40), "Actual print job")
        return document.tobytes()


@pytest.fixture
def job_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def _assert_job_warnings(caplog, expected):
    messages = [record.getMessage().casefold() for record in caplog.records if record.levelname == "WARNING"]
    assert len(messages) == len(expected)
    for fragments in expected:
        assert any(all(fragment.casefold() in message for fragment in fragments) for message in messages)


@pytest.mark.parametrize(
    "attributes,changed,warnings",
    [
        ({}, {}, []),
        (
            {
                "media": "iso_a4_210x297mm",
                "copies": 3,
                "print-color-mode": "monochrome",
                "orientation-requested": 5,
                "job-name": "Invoice",
            },
            {
                "media_size_mm": (210.0, 297.0),
                "copies": 3,
                "color_mode": "monochrome",
                "orientation_requested": 5,
                "job_name": "Invoice",
            },
            [],
        ),
        ({"copies": -4}, {"copies": 1}, []),
        ({"copies": 100}, {"copies": 99}, []),
        (
            {"copies": "three", "orientation-requested": "up"},
            {},
            [("copies", "three"), ("orientation-requested", "up")],
        ),
        ({"media": "vendor_roll"}, {}, [("media", "vendor_roll")]),
    ],
)
def test_print_job_forwards_document_options_and_reclaims_temporary_files(
    endpoint, request_finished, monkeypatch, pdf_document, job_directory, caplog, attributes, changed, warnings
):
    calls = []

    def spool(path, printer, **options):
        assert Path(path).read_bytes() == pdf_document
        with pymupdf.open(path) as document:
            assert len(document) == 1
        calls.append((printer, options))

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    encoded = b"".join(_wire_attribute(name, value) for name, value in attributes.items())
    header, groups = response_groups(_post(endpoint, request_packet(2, attributes=encoded, document=pdf_document)))
    assert header == (1, 1, 0, 42)
    assert groups[2] == {
        "job-id": (0x21, [42]),
        "job-uri": (0x45, ["ipp://127.0.0.1:631/ipp/print/job/42"]),
        "job-state": (0x23, [9]),
    }
    options = {
        "media_size_mm": None,
        "copies": 1,
        "color_mode": None,
        "orientation_requested": None,
        "job_name": None,
    }
    options.update(changed)
    assert calls == [('<Canon & "Office">', options)]
    assert list(job_directory.iterdir()) == []
    _assert_job_warnings(caplog, warnings)
    assert request_finished.wait(timeout=3)
    assert any("spooled" in message.casefold() and "42" in message for message in caplog.messages)


@pytest.mark.parametrize(
    "width,height,expected,warnings",
    [
        (10000, 15000, (100.0, 150.0), []),
        (100, 15000, (1.0, 150.0), []),
        (0, 15000, None, [("nonpositive", "media-col", "x-dimension", "0")]),
        (-1, 15000, None, [("nonpositive", "media-col", "x-dimension", "-1")]),
        ("bad-width", 15000, None, [("invalid", "media-col", "bad-width")]),
    ],
)
def test_print_job_uses_positive_media_collection_dimensions(
    endpoint, monkeypatch, pdf_document, job_directory, caplog, width, height, expected, warnings
):
    received = []

    def spool(path, printer, **options):
        with pymupdf.open(path) as document:
            assert len(document) == 1
        received.append(options["media_size_mm"])

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    attributes = (
        _wire_attribute("media-col", "", 0x34)
        + _wire_attribute("", "x-dimension", 0x4A)
        + _wire_attribute("", width)
        + _wire_attribute("", "y-dimension", 0x4A)
        + _wire_attribute("", height)
        + b"\x37\x00\x00\x00\x00"
    )
    response = _post(endpoint, request_packet(2, attributes=attributes, document=pdf_document))
    assert response[:4] == b"\x01\x01\x00\x00"
    assert received == [expected]
    assert list(job_directory.iterdir()) == []
    _assert_job_warnings(caplog, warnings)


def test_missing_document_is_rejected_without_spooling(endpoint, monkeypatch, job_directory, caplog):
    def spool(*args, **kwargs):
        pytest.fail("A document-less job must not reach the printer")

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    response = _post(endpoint, request_packet(2))
    assert struct.unpack("!Hi", response[2:8]) == (0x0400, 42)
    assert list(job_directory.iterdir()) == []
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    assert "document" in errors[0].getMessage().casefold()
    assert errors[0].exc_info is not None
    assert "document" in str(errors[0].exc_info[1]).casefold()


def test_printer_failure_is_reported_and_temporary_document_is_removed(
    endpoint, monkeypatch, pdf_document, job_directory, caplog
):
    def spool(path, printer, **options):
        with pymupdf.open(path) as document:
            assert len(document) == 1
        raise OSError("Printer went offline")

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    response = _post(endpoint, request_packet(2, document=pdf_document))
    assert struct.unpack("!Hi", response[2:8]) == (0x0500, 42)
    assert list(job_directory.iterdir()) == []
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    assert "spool" in errors[0].getMessage().casefold()
    assert errors[0].exc_info is not None
    assert isinstance(errors[0].exc_info[1], OSError)
    assert str(errors[0].exc_info[1]) == "Printer went offline"


def test_cleanup_failure_reports_the_retained_file_and_cause_without_losing_a_queued_job(
    endpoint, monkeypatch, pdf_document, job_directory, caplog
):
    queued = []

    def spool(path, printer, **options):
        queued.append(Path(path).read_bytes())

    unlink = Path.unlink

    def locked_file(path, *, missing_ok=False):
        if path.parent == job_directory:
            raise PermissionError(errno.EACCES, "File is still open", str(path))
        return unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    with monkeypatch.context() as filesystem:
        filesystem.setattr(Path, "unlink", locked_file)
        header, _ = response_groups(_post(endpoint, request_packet(2, document=pdf_document)))
    assert header == (1, 1, 0, 42)
    assert queued == [pdf_document]
    retained = list(job_directory.iterdir())
    assert len(retained) == 1
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    error = errors[0]
    assert str(retained[0]) in error.getMessage()
    assert "remove" in error.getMessage().casefold()
    assert error.exc_info is not None and isinstance(error.exc_info[1], PermissionError)
    assert error.exc_info[1].errno == errno.EACCES
    retained[0].unlink()


@pytest.mark.parametrize("kind", ["URF", "PWG"])
def test_raster_job_is_converted_before_spooling_and_all_generated_files_are_removed(
    endpoint, monkeypatch, job_directory, kind
):
    from tests.test_raster_behavior import raster_file

    received = []

    def spool(path, printer, **options):
        with pymupdf.open(path) as document:
            received.append((len(document), document[0].rect.width))

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    response = _post(endpoint, request_packet(2, document=raster_file(kind)))
    assert response[:4] == b"\x01\x01\x00\x00"
    assert received == [(1, pytest.approx(32 * 72 / 300))]
    assert list(job_directory.iterdir()) == []


@pytest.mark.parametrize("version", [(1, 1), (2, 0)])
def test_get_job_attributes_describes_a_completed_job(endpoint, version):
    header, groups = response_groups(_post(endpoint, request_packet(9, version=version, request_id=73)))
    assert header == (*version, 0, 73)
    assert groups[2] == {
        "job-id": (0x21, [73]),
        "job-state": (0x23, [9]),
        "job-state-reasons": (0x44, ["job-completed-successfully"]),
    }


@pytest.mark.parametrize("version", [(1, 1), (2, 0)])
def test_get_printer_attributes_operation_uses_the_configured_printer(endpoint, printer_system, version):
    from tests.windows_fakes import driver_mode

    spooler, _, _ = printer_system
    spooler.printers = {'<Canon & "Office">': driver_mode()}
    header, groups = response_groups(_post(endpoint, request_packet(11, version=version, request_id=19)))
    assert header == (*version, 0, 19)
    assert groups[4]["printer-name"] == (0x42, ['<Canon & "Office">'])
    assert groups[4]["printer-uri-supported"] == (0x45, ["ipp://127.0.0.1:631/ipp/print"])


def _raw_http(endpoint, body, headers=b"Transfer-Encoding: chunked\r\n"):
    with socket.create_connection(endpoint, timeout=3) as connection:
        connection.sendall(b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\n" + headers + b"\r\n" + body)
        connection.shutdown(socket.SHUT_WR)
        response = http.client.HTTPResponse(connection)
        response.begin()
        assert response.status == 200
        return response.read()


@pytest.mark.parametrize("body", [b"", b"invalid\r\n", b"-1\r\n", b"4\r\nab", b"1\r\naXX", b"0\r\n"])
def test_malformed_chunked_requests_return_bad_request_without_hanging(endpoint, caplog, body):
    response = _raw_http(endpoint, body)
    assert struct.unpack("!H", response[2:4])[0] == 0x0400
    assert any(
        record.exc_info
        and any(word in str(record.exc_info[1]).casefold() for word in ("truncat", "negative", "invalid"))
        for record in caplog.records
    )


@pytest.mark.parametrize("length,body", [(b"-1", b""), (b"invalid", b""), (b"10", b"short")])
def test_invalid_content_lengths_return_bad_request(endpoint, caplog, length, body):
    response = _raw_http(endpoint, body, b"Content-Length: " + length + b"\r\n")
    assert struct.unpack("!H", response[2:4])[0] == 0x0400
    assert any(
        record.exc_info
        and any(word in str(record.exc_info[1]).casefold() for word in ("truncat", "negative", "invalid"))
        for record in caplog.records
    )


@pytest.mark.parametrize("headers", [b"", b"Content-Length: 0\r\n"])
def test_an_empty_body_is_reported_as_missing_ipp_not_invalid_http_framing(endpoint, caplog, headers):
    header, _ = response_groups(_raw_http(endpoint, b"", headers))
    assert header == (2, 0, 0x0400, 0)
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    error = errors[0]
    assert "127.0.0.1" in error.getMessage()
    assert "malformed" in error.getMessage().casefold()
    assert error.exc_info is not None
    cause = error.exc_info[1]
    assert isinstance(cause, ValueError)
    assert "ipp" in str(cause).lower() and "short" in str(cause).lower()


def test_malformed_framing_closes_a_persistent_connection_without_waiting_for_more_input(endpoint):
    with socket.create_connection(endpoint, timeout=1) as connection:
        connection.sendall(
            b"POST /ipp/print HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\nContent-Length: -1\r\n\r\n"
        )
        response = http.client.HTTPResponse(connection)
        response.begin()
        header, _ = response_groups(response.read())
        assert header[2:] == (0x0400, 0)
        assert connection.recv(1) == b""


@pytest.mark.parametrize("ending", [b"", b"X-Finished: yes\r\n"])
def test_a_complete_ipp_packet_does_not_make_incomplete_chunk_framing_valid(endpoint, ending):
    packet = request_packet(4)
    body = f"{len(packet):x}\r\n".encode() + packet + b"\r\n0\r\n" + ending
    header, _ = response_groups(_raw_http(endpoint, body))
    assert header[2:] == (0x0400, 0)


@pytest.mark.parametrize("trailer_end", [b"\r\n", b"\n"])
def test_chunk_extensions_and_trailers_do_not_corrupt_the_ipp_packet(endpoint, trailer_end):
    title = b"A photo queued from the Canon printer status page"
    attribute = b"\x42\x00\x08job-name" + struct.pack("!H", len(title)) + title
    packet = request_packet(4, version=(2, 0), request_id=0x01020304, attributes=attribute)
    body = (
        f'{len(packet):X};client="air;print";finished=yes\r\n'.encode()
        + packet
        + b"\r\n0\r\nX-Finished: yes\r\n"
        + trailer_end
    )
    response = _raw_http(endpoint, body)
    assert response[:8] == b"\x02\x00\x00\x00\x01\x02\x03\x04"
