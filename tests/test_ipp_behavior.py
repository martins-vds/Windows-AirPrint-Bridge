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
from tests.test_printing_behavior import print_device as print_device


@pytest.fixture
def request_finished():
    return threading.Event()


@pytest.fixture
def endpoint(request_finished, printer_system):
    spooler, _, _ = printer_system
    spooler.printers['<Canon & "Office">'] = spooler.printers.pop("Canon")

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


def _wire_attribute(name, value, tag=None):
    name_bytes = name.encode("ascii")
    if isinstance(value, int):
        raw = struct.pack("!i", value)
        tag = tag or (0x23 if name == "orientation-requested" else 0x21)
    else:
        raw = value.encode("utf-8")
        tag = tag or 0x44
    return bytes([tag]) + struct.pack("!H", len(name_bytes)) + name_bytes + struct.pack("!H", len(raw)) + raw


def client_packet(operation, version=(1, 1), request_id=42, attributes=b"", document=b"", job_attributes=b""):
    mandatory = (
        _wire_attribute("attributes-charset", "utf-8", 0x47)
        + _wire_attribute("attributes-natural-language", "en-us", 0x48)
        + _wire_attribute("printer-uri", "ipp://127.0.0.1:631/ipp/print", 0x45)
    )
    fields = mandatory + attributes + (b"\x02" + job_attributes if job_attributes else b"")
    return request_packet(operation, version, request_id, fields, document)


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
    attributes = _wire_attribute("job-id", 987654) if operation == 8 else b""
    packet = client_packet(operation, attributes=attributes)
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
        assert struct.unpack("!BBHi", data[:8]) == (1, 1, 0x0406 if operation == 8 else 0, 42)
        assert b"attributes-charset\x00\x05utf-8" in data
        assert b"attributes-natural-language\x00\x05en-us" in data
        assert data[-1:] == b"\x03"
    finally:
        connection.close()
    assert any(
        "127.0.0.1" in message and "post" in message.casefold() and "200" in message for message in caplog.messages
    )


@pytest.mark.parametrize(
    "packet,operation,status",
    [(b"", None, 0x0400), (b"\x01\x01", None, 0x0400), (client_packet(0x7FFF), 0x7FFF, 0x0501)],
)
def test_bad_requests_return_an_ipp_error_not_http_failure(
    endpoint: tuple[str, int], caplog, packet, operation, status
):
    connection = http.client.HTTPConnection(*endpoint, timeout=3)
    try:
        connection.request("POST", "/ipp/print", body=packet)
        response = connection.getresponse()
        data = response.read()
        assert response.status == 200
        assert struct.unpack("!H", data[2:4])[0] == status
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


def test_legacy_media_collection_encoder_preserves_units_types_and_multiple_forms():
    attributes = bridge._encode_media_col_entry(
        "media-col", 101.63, 152.42, margin_hmm=317, media_source="manual", media_type="labels"
    )
    attributes += bridge._encode_media_col_entry(
        "", 210, 297, margin_hmm=0, media_source="alternate", media_type="stationery"
    )
    _, groups = response_groups(bridge.build_ipp_response(19, 0, b"\x04" + attributes))
    tag, forms = groups[4]["media-col"]
    assert tag == 0x34
    assert len(forms) == 2
    assert forms[0]["media-size"] == (
        0x34,
        {"x-dimension": (0x21, 10163), "y-dimension": (0x21, 15242)},
    )
    for member in ("media-top-margin", "media-bottom-margin", "media-left-margin", "media-right-margin"):
        assert forms[0][member] == (0x21, 317)
        assert forms[1][member] == (0x21, 0)
    assert forms[0]["media-source"] == (0x44, "manual")
    assert forms[0]["media-type"] == (0x44, "labels")
    assert forms[1]["media-size"][1]["y-dimension"] == (0x21, 29700)
    assert forms[1]["media-source"] == (0x44, "alternate")
    assert forms[1]["media-type"] == (0x44, "stationery")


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


@pytest.fixture
def pdf_document():
    with pymupdf.open() as document:
        page = document.new_page(width=144, height=216)
        page.insert_text((20, 40), "Actual print job")
        return document.tobytes()


@pytest.fixture
def job_directory(monkeypatch, tmp_path):
    directory = tmp_path / "documents"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.mark.parametrize("copies", [1, 3])
def test_print_job_produces_the_requested_copies_and_reclaims_documents(
    endpoint, print_device, pdf_document, job_directory, copies
):
    _, device, _, _ = print_device
    response = _post(
        endpoint,
        client_packet(
            2,
            attributes=_wire_attribute("job-name", "Invoice", 0x42),
            job_attributes=_wire_attribute("copies", copies),
            document=pdf_document,
        ),
    )
    header, groups = response_groups(response)
    assert header == (1, 1, 0, 42)
    assert groups[2]["job-state"] == (0x23, [3])
    assert device.jobs[0].title.startswith("Invoice")
    assert device.jobs[0].sheets == copies
    assert list(job_directory.iterdir()) == []


def test_missing_document_is_rejected_without_spooling(endpoint, monkeypatch, job_directory, caplog):
    def spool(*args, **kwargs):
        pytest.fail("A document-less job must not reach the printer")

    monkeypatch.setattr(bridge.IPPRequestHandler, "spooler", staticmethod(spool))
    response = _post(endpoint, client_packet(2))
    assert struct.unpack("!Hi", response[2:8]) == (0x0400, 42)
    assert list(job_directory.iterdir()) == []
    assert any(
        "document" in record.getMessage().casefold() and record.levelname == "WARNING" for record in caplog.records
    )


def test_printer_failure_is_reported_and_temporary_document_is_removed(
    endpoint, print_device, pdf_document, job_directory, caplog
):
    windows, device, _, _ = print_device
    device.failures["draw"] = OSError("Printer went offline")
    response = _post(endpoint, client_packet(2, document=pdf_document))
    assert struct.unpack("!Hi", response[2:8]) == (0x0500, 42)
    assert list(job_directory.iterdir()) == []
    errors = [record for record in caplog.records if record.exc_info]
    assert any(
        isinstance(record.exc_info[1], OSError) and str(record.exc_info[1]) == "Printer went offline"
        for record in errors
    )
    assert not windows.jobs
    assert device.jobs[0].state == "cancelled"


def test_cleanup_failure_reports_the_retained_file_and_cause_without_losing_a_queued_job(
    endpoint, print_device, monkeypatch, pdf_document, job_directory, caplog
):
    _, device, _, _ = print_device
    unlink = Path.unlink

    def locked_file(path, *, missing_ok=False):
        if path.parent == job_directory:
            raise PermissionError(errno.EACCES, "File is still open", str(path))
        return unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as filesystem:
        filesystem.setattr(Path, "unlink", locked_file)
        header, _ = response_groups(_post(endpoint, client_packet(2, document=pdf_document)))
    assert header == (1, 1, 0, 42)
    assert device.jobs[0].state == "queued"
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
    endpoint, print_device, job_directory, kind
):
    from tests.test_raster_behavior import raster_file

    _, device, _, _ = print_device
    mime = {"URF": "image/urf", "PWG": "image/pwg-raster"}[kind]
    response = _post(
        endpoint,
        client_packet(2, attributes=_wire_attribute("document-format", mime, 0x49), document=raster_file(kind)),
    )
    assert response[:4] == b"\x01\x01\x00\x00"
    assert device.jobs[0].state == "queued"
    assert len(device.jobs[0].page_colors) == 1
    assert list(job_directory.iterdir()) == []


@pytest.mark.parametrize("version", [(1, 1), (2, 0)])
def test_unknown_job_does_not_invent_completion_in_either_supported_version(endpoint, version):
    header, groups = response_groups(
        _post(endpoint, client_packet(9, version=version, request_id=73, attributes=_wire_attribute("job-id", 987654)))
    )
    assert header == (*version, 0x0406, 73)
    assert 2 not in groups


@pytest.mark.parametrize("version", [(1, 1), (2, 0)])
def test_get_printer_attributes_operation_uses_the_configured_printer(endpoint, printer_system, version):
    from tests.windows_fakes import driver_mode

    spooler, _, _ = printer_system
    spooler.printers = {'<Canon & "Office">': driver_mode()}
    header, groups = response_groups(_post(endpoint, client_packet(11, version=version, request_id=19)))
    assert header == (*version, 0, 19)
    assert groups[4]["printer-name"] == (0x42, ['<Canon & "Office">'])
    assert groups[4]["printer-uri-supported"] == (0x45, [f"ipp://{endpoint[0]}:{endpoint[1]}/ipp/print"])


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
    packet = client_packet(4, version=(2, 0), request_id=0x01020304, attributes=attribute)
    body = (
        f'{len(packet):X};client="air;print";finished=yes\r\n'.encode()
        + packet
        + b"\r\n0\r\nX-Finished: yes\r\n"
        + trailer_end
    )
    response = _raw_http(endpoint, body)
    assert response[:8] == b"\x02\x00\x00\x00\x01\x02\x03\x04"
