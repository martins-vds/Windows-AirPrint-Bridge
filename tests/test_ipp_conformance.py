"""Client-visible IPP semantics, independent of handler and storage structure."""

import io
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pymupdf
import pytest
import win32print
from PIL import Image

import airprint_bridge as bridge
from airprint.limits import ResourceLimits
from airprint.tracking import JobRegistry
from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_behavior import endpoint as endpoint
from tests.test_ipp_behavior import pdf_document as pdf_document
from tests.test_ipp_behavior import request_finished as request_finished
from tests.test_printing_behavior import print_device as print_device
from tests.test_raster_behavior import raster_file
from tests.windows_fakes import WindowsError

PRINTER_URI = "ipp://127.0.0.1:631/ipp/print"


@pytest.mark.parametrize("kind,mime", [("URF", "image/urf"), ("PWG", "image/pwg-raster")])
def test_incomplete_raster_documents_are_rejected_without_printing_their_valid_prefix(
    running_bridge, print_device, kind, mime
):
    _, gdi, _, _ = print_device
    first = raster_file(kind, count=2)
    last = raster_file(kind, body=b"")
    data = first + last[12 if kind == "URF" else 4 :]
    with running_bridge() as address:
        header, _ = response_groups(
            _post(address, packet(2, operation_attributes=(("document-format", mime, 0x49),), document=data))
        )
        assert header[2] == 0x0411
        assert not gdi.jobs


def attribute(name, value, tag):
    name = name.encode("ascii")
    if isinstance(value, bytes):
        pass
    elif tag == 0x22:
        value = bytes([value])
    elif tag in (0x21, 0x23):
        value = struct.pack("!i", value)
    elif isinstance(value, str):
        value = value.encode("utf-8")
    return bytes([tag]) + struct.pack("!H", len(name)) + name + struct.pack("!H", len(value)) + value


def packet(
    operation,
    *,
    request_id=73,
    operation_attributes=(),
    job_attributes=(),
    document=b"",
    printer_uri=PRINTER_URI,
    version=(1, 1),
):
    attributes = (
        ("attributes-charset", "utf-8", 0x47),
        ("attributes-natural-language", "en-us", 0x48),
        *((("printer-uri", printer_uri, 0x45),) if printer_uri is not None else ()),
        *operation_attributes,
    )
    body = b"\x01" + b"".join(attribute(*item) for item in attributes)
    if job_attributes:
        body += b"\x02" + b"".join(attribute(*item) for item in job_attributes)
    return struct.pack("!BBHi", *version, operation, request_id) + body + b"\x03" + document


def test_validate_job_rejects_an_unsupported_format_without_creating_a_job(endpoint):
    header, groups = response_groups(
        _post(endpoint, packet(4, operation_attributes=(("document-format", "application/postscript", 0x49),)))
    )
    assert header == (1, 1, 0x040A, 73)
    assert 2 not in groups


@pytest.mark.parametrize("operation", [8, 9])
def test_unknown_job_is_not_successfully_cancelled_or_invented_from_the_request_id(endpoint, operation):
    header, groups = response_groups(
        _post(endpoint, packet(operation, operation_attributes=(("job-id", 987654, 0x21),)))
    )
    assert header == (1, 1, 0x0406, 73)
    assert 2 not in groups


def test_unknown_operation_uses_the_ipp_operation_not_supported_status(endpoint):
    header, _ = response_groups(_post(endpoint, packet(0x7FFF)))
    assert header == (1, 1, 0x0501, 73)


def test_multiple_document_support_is_a_wire_boolean(endpoint, printer_system):
    spooler, _, _ = printer_system
    _, groups = response_groups(_post(endpoint, packet(11)))
    assert groups[4]["multiple-document-jobs-supported"] == (0x22, [False])


def test_printer_status_changes_when_windows_reports_a_busy_queue(endpoint, printer_system, monkeypatch):
    spooler, _, _ = printer_system
    windows_status = {"Status": 0, "cJobs": 0}
    get_printer = spooler.GetPrinter

    def get_status(handle, level):
        return {**get_printer(handle, level), **windows_status}

    monkeypatch.setattr(win32print, "GetPrinter", get_status)
    _, idle = response_groups(_post(endpoint, packet(11)))
    windows_status.update(Status=0x400, cJobs=3)  # PRINTER_STATUS_PRINTING
    _, busy = response_groups(_post(endpoint, packet(11)))
    assert idle[4]["printer-state"] == (0x23, [3])
    assert busy[4]["printer-state"] == (0x23, [4])
    assert busy[4]["queued-job-count"] == (0x21, [3])


@pytest.fixture
def running_bridge(print_device, tmp_path):
    @contextmanager
    def run(*, path=None, limits=None, clock=time.time, tls_context=None, port=0):
        class Handler(bridge.IPPRequestHandler):
            printer_name = "Canon"
            host_ip = "127.0.0.1"

        budgets = limits or ResourceLimits()
        jobs = JobRegistry(path or tmp_path / "jobs.sqlite3", budgets, clock=clock)
        server = bridge.ThreadedIPPServer(
            ("127.0.0.1", port), Handler, jobs=jobs, limits=budgets, tls_context=tls_context
        )
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
            assert not thread.is_alive()
            jobs.close()

    return run


def _submit(address, document, *, user="alice", name="Invoice", job_attributes=()):
    return response_groups(
        _post(
            address,
            packet(
                2,
                document=document,
                operation_attributes=(("requesting-user-name", user, 0x42), ("job-name", name, 0x42)),
                job_attributes=job_attributes,
            ),
        )
    )


def _job(address, identifier, *, request_id=74):
    return response_groups(
        _post(address, packet(9, request_id=request_id, operation_attributes=(("job-id", identifier, 0x21),)))
    )


def test_job_identity_and_windows_state_survive_a_server_restart(running_bridge, print_device, pdf_document, tmp_path):
    windows, gdi, _, _ = print_device
    database = tmp_path / "restart.sqlite3"
    with running_bridge(path=database) as address:
        header, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        assert header == (1, 1, 0, 73)
        assert identifier != 73
        assert created[2]["job-state"] == (0x23, [3])
        assert created[2]["job-name"] == (0x42, ["Invoice"])
        assert gdi.jobs[0].state == "queued"
    native_id = gdi.jobs[0].identifier
    windows.jobs[native_id]["Status"] = 0x10
    with running_bridge(path=database) as address:
        header, processing = _job(address, identifier, request_id=888)
        assert header == (1, 1, 0, 888)
        assert processing[2]["job-id"] == (0x21, [identifier])
        assert processing[2]["job-state"] == (0x23, [5])
        assert processing[2]["job-state-reasons"] == (0x44, ["job-printing"])
        _, second = _submit(address, pdf_document)
        assert second[2]["job-id"][1][0] != identifier


@pytest.mark.parametrize(
    "windows_status,state,reason",
    [
        (0, 3, "job-queued"),
        (1, 4, "job-queued"),
        (2, 6, "printer-stopped"),
        (4, 5, "processing-to-stop-point"),
        (8, 5, "job-incoming"),
        (16, 5, "job-printing"),
        (32, 6, "printer-stopped"),
        (64, 6, "printer-stopped"),
        (128, 9, "job-completed-successfully"),
        (256, 7, "job-canceled-at-device"),
        (512, 6, "printer-stopped"),
        (1024, 6, "printer-stopped"),
        (4096, 9, "queued-in-device"),
        (16384, 5, "job-incoming"),
        (16 | 4, 5, "processing-to-stop-point"),
    ],
)
def test_job_state_reflects_windows_not_an_assumption_about_paper_output(
    running_bridge, print_device, pdf_document, windows_status, state, reason
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        windows.jobs[gdi.jobs[0].identifier]["Status"] = windows_status
        _, current = _job(address, identifier)
        assert current[2]["job-state"] == (0x23, [state])
        assert current[2]["job-state-reasons"] == (0x44, [reason])


def test_a_purged_windows_job_has_unknown_disposition_not_fabricated_completion(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        del windows.jobs[gdi.jobs[0].identifier]
        header, current = _job(address, identifier)
        assert header[2] == 0
        assert current[2]["job-state"] == (0x12, [None])
        assert current[2]["job-state-reasons"] == (0x12, [None])
        assert "unknown" in current[2]["job-state-message"][1][0]


def test_cancellation_deletes_only_the_mapped_windows_job(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    unrelated = windows.queue_job("Canon", "Other application")
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert header[2] == 0
        assert set(windows.jobs) == {unrelated}
        assert windows.jobs[unrelated]["pDocument"] == "Other application"
        assert gdi.jobs[0].identifier != identifier
        _, cancelled = _job(address, identifier)
        assert cancelled[2]["job-state"] == (0x23, [7])
        repeated, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert repeated[2] == 0x0404


def test_job_uri_targets_the_same_job_after_the_request_id_changes(running_bridge, pdf_document):
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        uri = created[2]["job-uri"][1][0]
        header, current = response_groups(
            _post(
                address,
                packet(9, printer_uri=None, request_id=891, operation_attributes=(("job-uri", uri, 0x45),)),
            )
        )
        assert header == (1, 1, 0, 891)
        assert current[2]["job-id"] == created[2]["job-id"]


def test_a_recycled_windows_identifier_cannot_cancel_another_applications_job(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        native_id = gdi.jobs[0].identifier
        del windows.jobs[native_id]
        windows.next_job = native_id
        unrelated = windows.queue_job("Canon", "Unrelated document")
        header, _ = response_groups(_post(address, packet(8, operation_attributes=(("job-id", identifier, 0x21),))))
        assert header[2] == 0x0404
        assert windows.jobs[unrelated]["pDocument"] == "Unrelated document"


def test_get_jobs_lists_distinct_jobs_and_applies_owner_state_and_limit_filters(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, first = _submit(address, pdf_document)
        _, second = _submit(address, pdf_document, user="bob")
        _, third = _submit(address, pdf_document)
        identifiers = [job[2]["job-id"][1][0] for job in (first, second, third)]
        windows.jobs[gdi.jobs[0].identifier]["Status"] = 128
        header, groups = response_sequence(_post(address, packet(10)))
        assert header[2] == 0
        assert [group["job-id"][1][0] for tag, group in groups if tag == 2] == identifiers[1:]
        _, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
        )
        assert [group["job-id"][1][0] for tag, group in groups if tag == 2] == identifiers[:1]
        _, groups = response_sequence(
            _post(
                address,
                packet(
                    10,
                    operation_attributes=(
                        ("which-jobs", "all", 0x44),
                        ("my-jobs", True, 0x22),
                        ("requesting-user-name", "alice", 0x42),
                        ("limit", 1, 0x21),
                        ("requested-attributes", "job-originating-user-name", 0x44),
                        ("", "job-id", 0x44),
                    ),
                ),
            )
        )
        listed = [group for tag, group in groups if tag == 2]
        assert len(listed) == 1
        assert listed[0]["job-id"] == first[2]["job-id"]
        assert listed[0]["job-originating-user-name"] == (0x42, ["alice"])


def test_metadata_budget_rejects_new_jobs_then_reclaims_only_expired_finished_history(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    now = [1000.0]
    with running_bridge(limits=ResourceLimits(max_tracked_jobs=2), clock=lambda: now[0]) as address:
        _, first = _submit(address, pdf_document)
        _, second = _submit(address, pdf_document)
        busy, _ = _submit(address, pdf_document)
        assert busy[2] == 0x0507
        assert len(gdi.jobs) == 2
        windows.jobs[gdi.jobs[0].identifier]["Status"] = 128
        _job(address, first[2]["job-id"][1][0])
        now[0] += 599
        still_busy, _ = _submit(address, pdf_document)
        assert still_busy[2] == 0x0507
        now[0] += 1
        accepted, third = _submit(address, pdf_document)
        assert accepted[2] == 0
        assert third[2]["job-id"][1][0] > second[2]["job-id"][1][0]
        expired, _ = _job(address, first[2]["job-id"][1][0])
        assert expired[2] == 0x0406
        _, active = _job(address, second[2]["job-id"][1][0])
        assert active[2]["job-state"] == (0x23, [3])


def test_validate_job_does_not_consume_the_job_budget_or_send_a_document(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    with running_bridge(limits=ResourceLimits(max_tracked_jobs=1)) as address:
        _submit(address, pdf_document)
        before = set(windows.jobs)
        header, groups = response_groups(_post(address, packet(4, job_attributes=(("copies", 99, 0x21),))))
        assert header[2] == 0
        assert 2 not in groups
        assert set(windows.jobs) == before
        assert len(gdi.jobs) == 1


@pytest.mark.parametrize("stage", ["CreateDC", "draw"])
def test_cancellation_during_rendering_stops_output_and_releases_owned_resources(
    running_bridge, print_device, pdf_document, stage
):
    windows, gdi, _, _ = print_device
    entered, release = threading.Event(), threading.Event()

    def wait_for_cancel():
        entered.set()
        assert release.wait(timeout=3)

    gdi.hooks[stage] = wait_for_cancel
    with running_bridge() as address, ThreadPoolExecutor(max_workers=1) as clients:
        result = clients.submit(_submit, address, pdf_document)
        try:
            assert entered.wait(timeout=3)
            _, groups = response_sequence(_post(address, packet(10)))
            identifiers = [group["job-id"][1][0] for tag, group in groups if tag == 2]
            assert len(identifiers) == 1
            header, _ = response_groups(
                _post(address, packet(8, operation_attributes=(("job-id", identifiers[0], 0x21),)))
            )
            assert header[2] == 0
        finally:
            release.set()
        header, cancelled = result.result(timeout=3)
        assert header[2] == 0
        assert cancelled[2]["job-state"] == (0x23, [7])
        assert not windows.jobs
        assert all(job.state == "cancelled" for job in gdi.jobs)
    assert all(device.deleted for device in gdi.devices.values())


@pytest.mark.parametrize("operation", ["GetJob", "SetJob"])
def test_windows_access_errors_are_reported_not_disguised_as_completion_or_cancellation(
    running_bridge, print_device, pdf_document, operation
):
    windows, _, _, _ = print_device
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        windows.failures[operation] = WindowsError(5, operation, "Access denied")
        action = 9 if operation == "GetJob" else 8
        header, _ = response_groups(
            _post(address, packet(action, operation_attributes=(("job-id", identifier, 0x21),)))
        )
        assert header[2] == 0x0500
        assert len(windows.jobs) == 1


@pytest.mark.parametrize("image_format,mime", [("JPEG", "image/jpeg"), ("PNG", "image/png")])
def test_advertised_image_formats_reach_the_print_queue_as_real_rendered_pages(
    running_bridge, print_device, image_format, mime
):
    _, gdi, _, _ = print_device
    data = io.BytesIO()
    with Image.new("RGB", (72, 72), "red") as image:
        image.save(data, image_format)
    with running_bridge() as address:
        header, _ = response_groups(
            _post(
                address,
                packet(2, operation_attributes=(("document-format", mime, 0x49),), document=data.getvalue()),
            )
        )
        assert header[2] == 0
        assert gdi.jobs[0].state == "queued"
        red, green, blue = gdi.jobs[0].page_colors[0]
        assert red > 240 and green < 10 and blue < 10


def test_one_sided_jobs_do_not_inherit_a_drivers_duplex_default(running_bridge, print_device):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].Duplex = 2
    windows.printers["Canon"].Fields |= 0x1000
    with pymupdf.open() as document:
        document.new_page()
        document.new_page()
        data = document.tobytes()
    with running_bridge() as address:
        header, _ = _submit(address, data, job_attributes=(("sides", "one-sided", 0x44),))
        assert header[2] == 0
        assert gdi.jobs[0].sheets == 2


@pytest.mark.parametrize("operation", [2, 4])
@pytest.mark.parametrize("fidelity", [False, True])
@pytest.mark.parametrize(
    "unsupported",
    [
        ("copies", 0, 0x21),
        ("copies", 100, 0x21),
        ("copies", "three", 0x44),
        ("orientation-requested", 7, 0x23),
        ("media", "vendor_roll", 0x44),
        ("sides", "two-sided-long-edge", 0x44),
    ],
)
def test_print_and_validate_share_fidelity_rules_and_report_unsupported_values(
    running_bridge, print_device, pdf_document, operation, fidelity, unsupported
):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    operation,
                    operation_attributes=(("ipp-attribute-fidelity", fidelity, 0x22),),
                    job_attributes=(unsupported,),
                    document=pdf_document if operation == 2 else b"",
                ),
            )
        )
        assert header[2] == (0x040B if fidelity else 1)
        assert unsupported[0] in groups[5]
        if fidelity or operation == 4:
            assert not windows.jobs
            assert not gdi.jobs
        else:
            assert gdi.jobs[0].state == "queued"
            assert len(gdi.jobs[0].page_colors) == 1


@pytest.mark.parametrize("version", [(1, 0), (2, 1), (3, 0), (128, 200)])
def test_unsupported_protocol_versions_return_version_not_supported(endpoint, version, caplog):
    header, _ = response_groups(_post(endpoint, packet(10, version=version)))
    assert header == (2, 0, 0x0503, 73)
    assert any(f"IPP {version[0]}.{version[1]} " in message for message in caplog.messages)


@pytest.mark.parametrize("identifier", [0, -1])
def test_request_identifiers_must_be_positive(endpoint, identifier):
    header, _ = response_groups(_post(endpoint, packet(10, request_id=identifier)))
    assert header == (1, 1, 0x0400, identifier)


@pytest.mark.parametrize(
    "operation,attributes,status",
    [
        (10, (("limit", 0, 0x21),), 0x0400),
        (10, (("my-jobs", True, 0x22),), 0x0400),
        (10, (("which-jobs", "printing", 0x44),), 0x040B),
        (9, (), 0x0400),
        (9, (("job-id", -1, 0x21),), 0x0400),
        (9, (("job-id", "one", 0x44),), 0x0400),
        (10, (("job-id", 1, 0x21),), 0x0400),
        (4, (("compression", "gzip", 0x44),), 0x040F),
    ],
)
def test_invalid_operation_attributes_are_not_silently_accepted(endpoint, operation, attributes, status):
    header, _ = response_groups(_post(endpoint, packet(operation, operation_attributes=attributes)))
    assert header[2] == status


@pytest.mark.parametrize(
    "uri,status",
    [
        ("ipp://localhost/other-printer", 0x0406),
        ("https://localhost/ipp/print", 0x040C),
        ("ipp://localhost:invalid/ipp/print", 0x0400),
        ("ipp://localhost/ipp/print?printer=other", 0x0400),
    ],
)
def test_targets_must_identify_the_supported_printer(endpoint, uri, status):
    header, _ = response_groups(_post(endpoint, packet(10, printer_uri=uri)))
    assert header[2] == status


@pytest.mark.parametrize(
    "fields",
    [
        (("attributes-natural-language", "en-us", 0x48),),
        (("attributes-charset", "utf-8", 0x44), ("attributes-natural-language", "en-us", 0x48)),
        (("attributes-charset", "utf-8", 0x47), ("attributes-natural-language", "", 0x48)),
        (
            ("attributes-charset", "utf-8", 0x47),
            ("attributes-natural-language", "en-us", 0x48),
            ("attributes-charset", "utf-8", 0x47),
        ),
    ],
)
def test_required_operation_attributes_are_ordered_typed_and_single_valued(endpoint, fields):
    raw = struct.pack("!BBHi", 1, 1, 10, 73) + b"\x01" + b"".join(attribute(*item) for item in fields) + b"\x03"
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == 0x0400


def test_requested_attributes_control_what_the_client_receives(running_bridge, pdf_document):
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        header, groups = response_groups(
            _post(
                address,
                packet(
                    9,
                    operation_attributes=(
                        ("job-id", identifier, 0x21),
                        ("requested-attributes", "job-state", 0x44),
                    ),
                ),
            )
        )
        assert header[2] == 0
        assert groups[2] == {"job-state": (0x23, [3])}


def media_collection(width, height):
    return (
        ("media-col", b"", 0x34),
        ("", "media-size", 0x4A),
        ("", b"", 0x34),
        ("", "x-dimension", 0x4A),
        ("", width, 0x21),
        ("", "y-dimension", 0x4A),
        ("", height, 0x21),
        ("", b"", 0x37),
        ("", b"", 0x37),
    )


def test_media_collection_overrides_the_keyword_and_selects_an_actual_driver_form(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.forms.extend(
        [
            (257, {"x": 1016, "y": 1524}, "4 by 6 inches"),
            (256, {"x": 1000, "y": 1500}, "Photo"),
        ]
    )
    fields = (("media", "vendor_unknown", 0x44),) + media_collection(10000, 15000)
    with running_bridge() as address:
        header, _ = _submit(address, pdf_document, job_attributes=fields)
        assert header[2] == 0
        assert gdi.jobs[0].last_page.size == (round(100 * 72 / 25.4), round(150 * 72 / 25.4))


@pytest.mark.parametrize("width,height", [(0, 29700), (-1, 29700), (21000, 0), (11111, 22222)])
def test_invalid_or_unavailable_collection_sizes_are_rejected_with_fidelity(
    running_bridge, print_device, width, height
):
    windows, _, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(
            _post(
                address,
                packet(
                    4,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=media_collection(width, height),
                ),
            )
        )
        assert header[2] == 0x040B
        assert not windows.jobs


@pytest.mark.parametrize(
    "flags,state,reason",
    [
        (0x01, 5, "paused"),
        (0x02, 5, "other-error"),
        (0x04, 5, "shutdown"),
        (0x08, 5, "media-jam-error"),
        (0x10, 5, "media-empty-error"),
        (0x80, 5, "connecting-to-device-error"),
        (0x200, 4, "none"),
        (0x400, 4, "none"),
        (0x800, 5, "output-area-full-error"),
        (0x1000, 5, "other-error"),
        (0x4000, 4, "none"),
        (0x40000, 5, "toner-empty-error"),
        (0x100000, 5, "other-error"),
        (0x200000, 5, "other-error"),
        (0x400000, 5, "door-open-error"),
        (0x2000000, 5, "connecting-to-device-error"),
    ],
)
def test_windows_printer_conditions_are_exposed_without_a_false_idle_state(
    running_bridge, print_device, flags, state, reason
):
    windows, _, _, _ = print_device
    windows.status = flags
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        assert groups[4]["printer-state"] == (0x23, [state])
        assert reason in groups[4]["printer-state-reasons"][1]


def test_a_deleting_windows_printer_does_not_accept_new_jobs(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    windows.status = 4
    with running_bridge() as address:
        header, _ = _submit(address, pdf_document)
        assert header[2] == 0x0506
        assert not gdi.jobs


def test_cancellation_remains_processing_until_windows_acknowledges_deletion(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.delayed_delete = True
    with running_bridge() as address:
        _, created = _submit(address, pdf_document)
        identifier = created[2]["job-id"][1][0]
        cancel = packet(8, operation_attributes=(("job-id", identifier, 0x21),))
        assert response_groups(_post(address, cancel))[0][2] == 0
        assert response_groups(_post(address, cancel))[0][2] == 0
        _, stopping = _job(address, identifier)
        assert stopping[2]["job-state"] == (0x23, [5])
        assert stopping[2]["job-state-reasons"] == (0x44, ["processing-to-stop-point"])
        windows.jobs[gdi.jobs[0].identifier]["Status"] = 256
        _, stopped = _job(address, identifier)
        assert stopped[2]["job-state"] == (0x23, [7])
        assert stopped[2]["job-state-reasons"] == (0x44, ["job-canceled-by-user"])


def test_an_acknowledged_submission_is_not_failed_by_a_subsequent_status_read(
    running_bridge, print_device, pdf_document
):
    windows, _, _, _ = print_device
    windows.failures["GetJob"] = WindowsError(5, "GetJob", "Job status access denied")
    with running_bridge() as address:
        header, created = _submit(address, pdf_document)
        assert header[2] == 0
        assert created[2]["job-state"] == (0x23, [3])
        assert len(windows.jobs) == 1
        failed_query, _ = _job(address, created[2]["job-id"][1][0])
        assert failed_query[2] == 0x0500


@pytest.mark.parametrize(
    "mime,document",
    [
        ("application/pdf", b"%PDF-1.7\nbroken"),
        ("image/jpeg", b"\xff\xd8\xffbroken"),
        ("image/png", b"\x89PNG\r\n\x1a\nbroken"),
        ("image/urf", b"UNIRAST\x00\x00\x00\x00\x01broken"),
        ("image/pwg-raster", b"RaS2broken"),
    ],
)
def test_corrupt_documents_are_client_format_errors_not_printer_failures(running_bridge, print_device, mime, document):
    windows, _, _, _ = print_device
    with running_bridge() as address:
        header, _ = response_groups(
            _post(address, packet(2, operation_attributes=(("document-format", mime, 0x49),), document=document))
        )
        assert header[2] == 0x0411
        assert not windows.jobs
        _, groups = response_sequence(
            _post(
                address,
                packet(
                    10, operation_attributes=(("which-jobs", "completed", 0x44), ("requested-attributes", "all", 0x44))
                ),
            )
        )
        failed = [group for tag, group in groups if tag == 2]
        assert len(failed) == 1
        assert failed[0]["job-state"] == (0x23, [8])
        assert failed[0]["job-state-reasons"] == (0x44, ["document-format-error"])


@pytest.mark.parametrize(
    "extra",
    [
        ("my-jobs", b"\x02", 0x22),
        ("my-jobs", b"\x00\x01", 0x22),
        ("job-id", b"\x01", 0x21),
        ("requesting-user-name", b"\xff", 0x42),
    ],
)
def test_malformed_scalar_wire_values_are_rejected_before_operation_dispatch(endpoint, extra):
    header, _ = response_groups(_post(endpoint, packet(10, operation_attributes=(extra,))))
    assert header[2] == 0x0400


def test_job_settings_in_the_operation_group_are_not_silently_discarded(running_bridge):
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(4, operation_attributes=(("copies", 99, 0x21),))))
        assert header[2] == 0x0400


def test_ipp_settings_are_not_silently_lost_when_the_configured_device_cannot_be_created(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].Duplex = 2
    gdi.failures["CreateDC"] = OSError("Driver rejected the requested device settings")
    with running_bridge() as address:
        header, _ = _submit(address, pdf_document)
        assert header[2] == 0x0500
        assert not windows.jobs
        assert not gdi.jobs


@pytest.mark.parametrize("group", [2, 4])
def test_query_operations_reject_job_template_or_response_only_groups(endpoint, group):
    raw = packet(10)[:-1] + bytes([group]) + attribute("copies", 1, 0x21) + b"\x03"
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == 0x0400


def test_operation_attributes_cannot_follow_the_job_template_group(endpoint):
    raw = packet(4, job_attributes=(("copies", 1, 0x21),))[:-1]
    raw += b"\x01" + attribute("job-name", "Late operation attribute", 0x42) + b"\x03"
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == 0x0400


def test_an_unsupported_character_set_is_reported_as_such(endpoint):
    raw = (
        struct.pack("!BBHi", 1, 1, 10, 73)
        + b"\x01"
        + attribute("attributes-charset", "us-ascii", 0x47)
        + attribute("attributes-natural-language", "en-us", 0x48)
        + attribute("printer-uri", PRINTER_URI, 0x45)
        + b"\x03"
    )
    header, _ = response_groups(_post(endpoint, raw))
    assert header[2] == 0x040D


def test_an_unknown_requested_attribute_is_omitted_instead_of_invented(running_bridge):
    with running_bridge() as address:
        header, groups = response_groups(
            _post(address, packet(11, operation_attributes=(("requested-attributes", "nonexistent-attribute", 0x44),)))
        )
        assert header[2] == 0
        assert set(groups) == {1}


def test_restart_recovers_a_crashed_submission_without_claiming_it_was_printed(running_bridge, tmp_path):
    path = tmp_path / "crashed.sqlite3"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import conftest
import os
import sys
from pathlib import Path
from airprint.limits import ResourceLimits
from airprint.tracking import JobRegistry

registry = JobRegistry(Path(sys.argv[1]), ResourceLimits())
with registry.submitting("Canon", "Interrupted submission", "alice") as submission:
    print(submission.job.id, flush=True)
    os._exit(73)
""",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 73, result.stderr
    identifier = int(result.stdout.strip())
    with running_bridge(path=path) as address:
        header, groups = _job(address, identifier)
        assert header[2] == 0
        assert groups[2]["job-state"] == (0x23, [8])
        assert groups[2]["job-state-reasons"] == (0x44, ["aborted-by-system"])


def test_job_history_expiring_during_a_slow_native_query_does_not_break_listing(
    running_bridge, print_device, pdf_document, monkeypatch
):
    windows, gdi, _, _ = print_device
    now = [0.0]
    with running_bridge(limits=ResourceLimits(finished_retention_minutes=1), clock=lambda: now[0]) as address:
        _, first = _submit(address, pdf_document)
        _, second = _submit(address, pdf_document)
        first_id = first[2]["job-id"][1][0]
        second_id = second[2]["job-id"][1][0]
        windows.jobs[gdi.jobs[1].identifier]["Status"] = 0x80
        assert _job(address, second_id)[1][2]["job-state"] == (0x23, [9])
        get_job = windows.GetJob

        def delayed_status(handle, identifier, level):
            status = get_job(handle, identifier, level)
            now[0] += 61
            return status

        monkeypatch.setattr(win32print, "GetJob", delayed_status)
        header, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "all", 0x44),)))
        )
        assert header[2] == 0
        assert [attributes["job-id"][1][0] for group, attributes in groups if group == 2] == [first_id]


@pytest.mark.parametrize(
    "members,diagnostic",
    [
        ((("", "", 0x4A), ("", b"", 0x37)), "member"),
        ((("", "media-size", 0x4A), ("", b"", 0x37)), "value"),
        (
            (("", "media-size", 0x4A), ("", 1, 0x21), ("", "media-size", 0x4A), ("", 2, 0x21), ("", b"", 0x37)),
            "duplicate",
        ),
        ((("", "media-size", 0x4A), ("", "other-member", 0x4A), ("", 1, 0x21), ("", b"", 0x37)), "value"),
        ((("", 1, 0x21), ("", b"", 0x37)), "member"),
        ((("invalid-name", "media-size", 0x4A), ("", 1, 0x21), ("", b"", 0x37)), "name"),
        (media_collection(21000, 29700)[1:-1] + (("", b"not-empty", 0x37),), "empty"),
        ((("", "media-size", 0x4A), ("", 1, 0x21)), "unterminated"),
    ],
)
def test_malformed_collections_are_bad_requests_with_explanatory_diagnostics(endpoint, members, diagnostic, caplog):
    fields = (("media-col", b"", 0x34),) + members
    header, _ = response_groups(_post(endpoint, packet(4, job_attributes=fields)))
    assert header[2] == 0x0400
    assert any(record.levelname == "WARNING" and diagnostic in record.getMessage().lower() for record in caplog.records)


def test_changing_attribute_groups_in_the_middle_of_a_collection_is_a_bad_request(endpoint):
    raw = packet(4, job_attributes=(("media-col", b"", 0x34),))[:-1]
    raw += b"\x04" + attribute("", "media-size", 0x4A) + attribute("", 1, 0x21) + attribute("", b"", 0x37) + b"\x03"
    assert response_groups(_post(endpoint, raw))[0][2] == 0x0400


def test_a_client_can_filter_all_pending_jobs_by_owner_and_request_only_identifiers(running_bridge, pdf_document):
    with running_bridge() as address:
        _, alice = _submit(address, pdf_document, user="alice")
        _, bob = _submit(address, pdf_document, user="bob")
        attributes = (
            ("which-jobs", "all", 0x44),
            ("my-jobs", True, 0x22),
            ("requesting-user-name", "alice", 0x42),
            ("requested-attributes", "job-id", 0x44),
        )
        header, groups = response_sequence(_post(address, packet(10, operation_attributes=attributes)))
        assert header[2] == 0
        assert [values for group, values in groups if group == 2] == [{"job-id": (0x21, [alice[2]["job-id"][1][0]])}]
        assert bob[2]["job-id"] != alice[2]["job-id"]


def test_completed_jobs_are_returned_newest_first(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        _, older = _submit(address, pdf_document)
        _, newer = _submit(address, pdf_document)
        for job in gdi.jobs:
            windows.jobs[job.identifier]["Status"] = 0x80
        header, groups = response_sequence(
            _post(address, packet(10, operation_attributes=(("which-jobs", "completed", 0x44),)))
        )
        assert header[2] == 0
        assert [values["job-id"][1][0] for group, values in groups if group == 2] == [
            newer[2]["job-id"][1][0],
            older[2]["job-id"][1][0],
        ]


def test_an_unsupported_job_selection_is_returned_to_the_client_in_the_unsupported_group(endpoint, caplog):
    header, groups = response_groups(
        _post(endpoint, packet(10, operation_attributes=(("which-jobs", "pending-all", 0x44),)))
    )
    assert header[2] == 0x040B
    assert groups[5]["which-jobs"] == (0x44, ["pending-all"])
    assert any(
        record.levelname == "WARNING" and "which-jobs" in record.getMessage().lower() for record in caplog.records
    )


def test_default_printing_uses_the_drivers_custom_form_not_an_unrelated_first_form(
    running_bridge, print_device, pdf_document
):
    windows, gdi, _, _ = print_device
    windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
    mode = windows.printers["Canon"]
    mode.PaperSize, mode.PaperWidth, mode.PaperLength = 256, 1000, 1500
    with running_bridge() as address:
        header, _ = _submit(address, pdf_document)
        assert header[2] == 0
        assert gdi.jobs[0].last_page.size == (round(100 * 72 / 25.4), round(150 * 72 / 25.4))


def test_language_qualified_utf8_names_are_preserved_in_job_history(running_bridge, pdf_document):
    title = "R\u00e9sum\u00e9".encode()
    qualified = b"\x00\x02fr" + struct.pack("!H", len(title)) + title
    with running_bridge() as address:
        header, created = response_groups(
            _post(
                address,
                packet(2, operation_attributes=(("job-name", qualified, 0x36),), document=pdf_document),
            )
        )
        assert header[2] == 0
        _, fetched = _job(address, created[2]["job-id"][1][0])
        assert fetched[2]["job-name"] == (0x42, ["R\u00e9sum\u00e9"])


@pytest.mark.parametrize("value", [b"\x00", b"\x00\x02fr\x00\x02x", b"\x00\x06fr\x00\x01x"])
def test_inconsistent_language_qualified_name_lengths_are_bad_requests(endpoint, value):
    header, _ = response_groups(_post(endpoint, packet(4, operation_attributes=(("job-name", value, 0x36),))))
    assert header[2] == 0x0400
