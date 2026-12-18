"""Client selection and returned resource locations stay usable across operations."""

from urllib.parse import urlsplit

import pytest
import win32con
import win32print

from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import _job, _submit, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("selection", ["all", "printer-description"])
def test_an_explicit_all_or_description_query_returns_the_complete_printer_description(running_bridge, selection):
    with running_bridge(clock=lambda: 1700000000.0) as address:
        _, baseline = response_groups(_post(address, packet(11)))
        header, selected = response_groups(
            _post(address, packet(11, operation_attributes=(("requested-attributes", selection, 0x44),)))
        )
        assert header[2] == 0
        if selection == "all":
            assert selected[4] == baseline[4]
        else:
            assert "copies-default" not in selected[4]
            assert selected[4]["printer-uri-supported"] == baseline[4]["printer-uri-supported"]
        assert selected[4]["printer-name"] == (0x42, ["Canon"])


def test_a_client_can_request_several_printer_attributes_without_corrupting_the_wire_response(running_bridge):
    attributes = (
        ("requested-attributes", "printer-name", 0x44),
        ("", "printer-state", 0x44),
    )
    with running_bridge() as address:
        header, selected = response_groups(_post(address, packet(11, operation_attributes=attributes)))
        assert header[2] == 0
        assert selected[4] == {"printer-name": (0x42, ["Canon"]), "printer-state": (0x23, [3])}


@pytest.mark.parametrize("selection", ["job-description", "job-template"])
def test_job_selection_groups_can_be_combined_with_individual_attributes(running_bridge, pdf_document, selection):
    with running_bridge() as address:
        _, created = _submit(address, pdf_document, name="Grouped invoice", job_attributes=(("copies", 2, 0x21),))
        identifier = created[2]["job-id"][1][0]
        extra = "copies" if selection == "job-description" else "job-name"
        header, selected = response_groups(
            _post(
                address,
                packet(
                    9,
                    operation_attributes=(
                        ("job-id", identifier, 0x21),
                        ("requested-attributes", selection, 0x44),
                        ("", extra, 0x44),
                    ),
                ),
            )
        )
        assert header[2] == 0
        assert selected[2]["copies"] == (0x21, [2])
        assert selected[2]["job-name"] == (0x42, ["Grouped invoice"])
        if selection == "job-description":
            assert selected[2]["job-id"] == (0x21, [identifier])
            assert selected[2]["job-state"] == (0x23, [3])
            assert "media" not in selected[2] and "print-color-mode" not in selected[2]
        else:
            assert selected[2]["media"] == (0x44, ["iso_a4_210x297mm"])
            assert "job-id" not in selected[2] and "job-state" not in selected[2]


def test_returned_job_uris_use_the_reachable_bridge_host_and_preserve_resource_identity(running_bridge, pdf_document):
    with running_bridge() as address:
        _, created = _submit(address, pdf_document, name="Client document")
        identifier = created[2]["job-id"][1][0]
        _, listed = response_sequence(_post(address, packet(10)))
        assert [set(values) for group, values in listed if group == 2] == [{"job-id", "job-uri"}]
        _, queried = _job(address, identifier)
        descriptions = [created[2], queried[2], *(values for group, values in listed if group == 2)]
        for job in descriptions:
            assert job["job-uri"][0] == 0x45
            uri = job["job-uri"][1][0]
            location = urlsplit(uri)
            assert location.hostname == address[0]
            assert location.port == address[1]
            host = location.hostname
            header, same_job = response_groups(
                _post(
                    (host, address[1]),
                    packet(9, printer_uri=None, operation_attributes=(("job-uri", uri, 0x45),)),
                )
            )
            assert header[2] == 0
            assert same_job[2]["job-id"] == (0x21, [identifier])
            assert same_job[2]["job-name"] == (0x42, ["Client document"])


def test_pending_work_is_reported_as_processing_even_when_windows_has_not_set_printing_flags(
    running_bridge, print_device, pdf_document
):
    windows, _, _, _ = print_device
    with running_bridge() as address:
        _, idle = response_groups(_post(address, packet(11)))
        assert idle[4]["printer-state"] == (0x23, [3])
        assert idle[4]["printer-state-reasons"] == (0x44, ["none"])
        _submit(address, pdf_document)
        windows.status = 0
        _, busy = response_groups(_post(address, packet(11)))
        assert busy[4]["queued-job-count"] == (0x21, [1])
        assert busy[4]["printer-state"] == (0x23, [4])


def test_a_paused_queue_does_not_falsely_report_that_new_jobs_are_prohibited(
    running_bridge, print_device, pdf_document
):
    windows, _, _, _ = print_device
    windows.status = 1
    with running_bridge() as address:
        _, paused = response_groups(_post(address, packet(11)))
        assert paused[4]["printer-is-accepting-jobs"] == (0x22, [True])
        assert paused[4]["printer-state"] == (0x23, [5])
        assert _submit(address, pdf_document)[0][2] == 0


def test_an_unlisted_custom_driver_default_uses_an_available_form_with_an_explicit_warning(
    running_bridge, print_device, pdf_document, caplog
):
    windows, gdi, _, _ = print_device
    windows.printers["Canon"].PaperSize = 0
    with running_bridge() as address:
        header, printer = response_groups(_post(address, packet(11)))
        assert header[2] == 0
        chosen = printer[4]["media-default"][1][0]
        assert chosen in printer[4]["media-supported"][1]
        assert any(record.levelname == "WARNING" and chosen in record.getMessage() for record in caplog.records)
        assert _submit(address, pdf_document)[0][2] == 0
        assert gdi.jobs[0].last_page.size == (round(210 * 72 / 25.4), round(297 * 72 / 25.4))


def test_forms_changing_between_native_capability_queries_do_not_produce_a_partial_description(
    running_bridge, print_device, monkeypatch
):
    windows, _, _, _ = print_device
    capabilities = windows.DeviceCapabilities

    def add_form_after_identifiers(printer, port, capability):
        result = capabilities(printer, port, capability)
        if capability == win32con.DC_PAPERS:
            windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
        return result

    monkeypatch.setattr(win32print, "DeviceCapabilities", add_form_after_identifiers)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11)))
        assert header[2] == 0x0500
        assert 4 not in groups
