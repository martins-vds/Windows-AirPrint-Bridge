"""Use advertised capabilities to negotiate real HTTP print and management requests."""

import io
import struct
from pathlib import Path

import pytest
from PIL import Image

from tests.ipp_wire import response_groups, response_sequence
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import attribute, media_collection, packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device
from tests.test_raster_behavior import raster_file


class Client:
    def __init__(self, address):
        self.address = address
        header, groups = response_groups(
            _post(
                address,
                packet(
                    11,
                    operation_attributes=(
                        ("requested-attributes", "all", 0x44),
                        ("", "media-col-database", 0x44),
                    ),
                ),
            )
        )
        assert header[2] == 0
        self.capabilities = groups[4]
        self.charset = self.values("charset-configured", 0x47)[0]
        self.language = self.values("natural-language-configured", 0x48)[0]
        self.printer_uri = self.values("printer-uri-supported", 0x45)[0]
        assert "ipp-everywhere" in self.values("ipp-features-supported", 0x44)
        assert "none" in self.values("uri-security-supported", 0x44)
        assert "none" in self.values("uri-authentication-supported", 0x44)
        assert self.charset.lower() in [value.lower() for value in self.values("charset-supported", 0x47)]
        assert self.language.lower() in [
            value.lower() for value in self.values("generated-natural-language-supported", 0x48)
        ]

    def values(self, name, tag):
        actual_tag, values = self.capabilities[name]
        assert actual_tag == tag
        assert values
        return values

    def send(
        self, operation, *, version=(1, 1), job_uri=None, operation_attributes=(), job_attributes=(), document=b""
    ):
        assert operation in self.values("operations-supported", 0x23)
        assert ".".join(map(str, version)) in self.values("ipp-versions-supported", 0x44)
        if operation in (2, 4, 5):
            creation_attributes = self.values("job-creation-attributes-supported", 0x44)
            for name, _, _ in (*operation_attributes, *job_attributes):
                if name and name != "compression":
                    assert name in creation_attributes
        target = ("job-uri", job_uri, 0x45) if job_uri else ("printer-uri", self.printer_uri, 0x45)
        attributes = (
            ("attributes-charset", self.charset, 0x47),
            ("attributes-natural-language", self.language, 0x48),
            target,
            *operation_attributes,
        )
        body = b"\x01" + b"".join(attribute(*item) for item in attributes)
        if job_attributes:
            body += b"\x02" + b"".join(attribute(*item) for item in job_attributes)
        raw = struct.pack("!BBHi", *version, operation, 191) + body + b"\x03" + document
        return _post(self.address, raw)


def test_a_client_queries_format_specific_constraints_before_validating_a_combined_template(running_bridge):
    with running_bridge() as address:
        client = Client(address)
        assert "document-format" in client.values("printer-get-attributes-supported", 0x44)
        selection = (
            "preferred-attributes"
            if client.values("preferred-attributes-supported", 0x22)[0]
            else "requested-attributes"
        )
        header, groups = response_groups(
            client.send(
                11,
                operation_attributes=(
                    ("document-format", "application/pdf", 0x49),
                    (selection, "job-constraints-supported", 0x44),
                    ("", "job-resolvers-supported", 0x44),
                ),
            )
        )
        assert header[2] == 0
        assert groups[4] == {
            "job-constraints-supported": (0x13, [None]),
            "job-resolvers-supported": (0x13, [None]),
        }
        header, _ = response_groups(
            client.send(
                4,
                operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                job_attributes=(
                    ("copies", 2, 0x21),
                    ("print-color-mode", "monochrome", 0x44),
                    ("orientation-requested", 4, 0x23),
                    ("sides", "one-sided", 0x44),
                ),
            )
        )
        assert header[2] == 0


def test_a_client_uses_advertised_cancel_my_jobs_without_canceling_another_users_job(running_bridge):
    with running_bridge() as address:
        client = Client(address)
        jobs = {}
        for owner in ("alice", "bob"):
            header, created = response_groups(
                client.send(5, operation_attributes=(("requesting-user-name", owner, 0x42),))
            )
            assert header[2] == 0
            jobs[owner] = created[2]["job-uri"][1][0]
        header, _ = response_groups(client.send(0x39, operation_attributes=(("requesting-user-name", "alice", 0x42),)))
        assert header[2] == 0
        for owner, state in (("alice", 7), ("bob", 4)):
            header, response = response_groups(client.send(9, job_uri=jobs[owner]))
            assert header[2] == 0
            assert response[2]["job-state"] == (0x23, [state])


@pytest.mark.parametrize("version", [(1, 1), (2, 0)])
def test_a_client_negotiates_encoding_and_manages_the_job_using_its_returned_uri(
    running_bridge, print_device, tmp_path, version
):
    _, gdi, _, _ = print_device
    document = Path(make_pdf(tmp_path / "negotiated.pdf")).read_bytes()
    with running_bridge() as address:
        client = Client(address)
        default_format = client.values("document-format-default", 0x49)[0]
        assert default_format.lower() in [value.lower() for value in client.values("document-format-supported", 0x49)]
        default_copies = client.values("copies-default", 0x21)[0]
        lower, upper = client.values("copies-supported", 0x33)[0]
        assert lower <= default_copies <= upper
        title = "Résumé".encode(client.charset)
        assert client.values("requesting-user-uri-supported", 0x22) == [True]
        attributes = (
            ("job-name", title, 0x42),
            ("requesting-user-name", "alice", 0x42),
            ("requesting-user-uri", "mailto:alice@example.test", 0x45),
            ("ipp-attribute-fidelity", True, 0x22),
        )
        valid, _ = response_groups(
            client.send(4, version=version, operation_attributes=attributes, job_attributes=(("copies", upper, 0x21),))
        )
        assert valid[2] == 0
        accepted, created = response_groups(
            client.send(2, version=version, operation_attributes=attributes, document=document)
        )
        assert accepted == (*version, 0, 191)
        assert len(gdi.jobs[0].page_colors) == default_copies
        default_size = client.values("media-col-default", 0x34)[0]["media-size"][1]
        expected_page = tuple(
            round(default_size[dimension][1] * 72 / 2540) for dimension in ("x-dimension", "y-dimension")
        )
        if client.values("orientation-requested-default", 0x23)[0] in (4, 5):
            expected_page = expected_page[::-1]
        assert gdi.jobs[0].last_page.size == expected_page
        assert created[2]["job-name"] == (0x42, ["Résumé"])
        assert created[2]["job-state-reasons"] == (0x44, ["job-queued"])
        assert created[2]["job-originating-user-name"] == (0x42, ["alice"])
        assert created[2]["job-originating-user-uri"] == (0x45, ["mailto:alice@example.test"])
        job_uri = created[2]["job-uri"][1][0]
        identifier = created[2]["job-id"][1][0]
        status, job = response_groups(
            client.send(
                9,
                version=version,
                job_uri=job_uri,
                operation_attributes=(("requested-attributes", "job-description", 0x44),),
            )
        )
        assert status[2] == 0
        assert job[2]["job-id"] == (0x21, [identifier])
        assert job[2]["job-printer-uri"] == (0x45, [client.printer_uri])
        listed, groups = response_sequence(client.send(10, version=version))
        assert listed[2] == 0
        assert [values["job-id"][1][0] for group, values in groups if group == 2] == [identifier]
        canceled, _ = response_groups(client.send(8, version=version, job_uri=job_uri))
        assert canceled[2] == 0
        _, finished = response_groups(client.send(9, version=version, job_uri=job_uri))
        assert finished[2]["job-state"] == (0x23, [7])
        for selection in ("not-completed", "completed", "all"):
            assert selection in client.values("which-jobs-supported", 0x44)
            selected, groups = response_sequence(
                client.send(10, version=version, operation_attributes=(("which-jobs", selection, 0x44),))
            )
            assert selected[2] == 0
            assert [values["job-id"][1][0] for group, values in groups if group == 2] == (
                [] if selection == "not-completed" else [identifier]
            )
        printer_header, printer = response_groups(
            client.send(
                11, version=version, operation_attributes=(("requested-attributes", "printer-description", 0x44),)
            )
        )
        assert printer_header[2] == 0
        assert printer[4]["printer-state"] == (0x23, [3])
        assert "print-color-mode-supported" not in printer[4]
        assert "multiple-document-handling-supported" not in printer[4]


@pytest.mark.parametrize("finalization", ["last-document", "close-job"])
@pytest.mark.parametrize("override_document", [1, 2])
def test_a_client_stages_and_closes_a_document_using_the_advertised_operations(
    running_bridge, print_device, tmp_path, finalization, override_document
):
    _, gdi, _, _ = print_device
    document = Path(make_pdf(tmp_path / "staged-client.pdf")).read_bytes()
    with running_bridge() as address:
        client = Client(address)
        assert "ipp-everywhere-server" in client.values("ipp-features-supported", 0x44)
        header, created = response_groups(
            client.send(
                5,
                operation_attributes=(("job-name", "Held invoice", 0x42),),
                job_attributes=(
                    ("print-color-mode", "monochrome", 0x44),
                    ("overrides", b"", 0x34),
                    ("", "pages", 0x4A),
                    ("", struct.pack("!ii", 1, 1), 0x33),
                    ("", "document-numbers", 0x4A),
                    ("", struct.pack("!ii", override_document, override_document), 0x33),
                    ("", "print-color-mode", 0x4A),
                    ("", "color", 0x44),
                    ("", b"", 0x37),
                ),
            )
        )
        assert header[2] == 0 and not gdi.jobs
        pending = created[2]
        assert pending["job-state"] == (0x23, [4])
        assert pending["job-state-reasons"] == (0x44, ["job-data-insufficient"])
        message_tag, messages = pending["job-state-message"]
        assert message_tag == 0x41 and "job-data-insufficient" in messages[0]
        assert pending["job-impressions"] == (0x12, [None])
        assert pending["date-time-at-processing"] == (0x13, [None])
        assert pending["date-time-at-completed"] == (0x13, [None])
        job_uri = created[2]["job-uri"][1][0]
        header, _ = response_groups(
            client.send(
                6,
                job_uri=job_uri,
                operation_attributes=(("last-document", finalization == "last-document", 0x22),),
                document=document,
            )
        )
        assert header[2] == 0
        if finalization == "close-job":
            assert not gdi.jobs
            header, _ = response_groups(client.send(0x3B, job_uri=job_uri))
            assert header[2] == 0
        assert len(gdi.jobs) == 1 and gdi.jobs[0].sheets == 1
        red, green, blue = gdi.jobs[0].page_colors[0]
        assert (red > green == blue) if override_document == 1 else (red == green == blue)
        header, retained = response_groups(client.send(9, job_uri=job_uri))
        assert header[2] == 0
        assert retained[2]["job-name"] == (0x42, ["Held invoice"])
        assert retained[2]["job-state"] == (0x23, [3])


@pytest.mark.parametrize("color", [False, True])
def test_negotiated_media_color_orientation_and_simplex_settings_control_the_rendered_job(
    running_bridge, print_device, tmp_path, color
):
    windows, gdi, _, _ = print_device
    windows.color = int(color)
    windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
    windows.printers["Canon"].Duplex = 2
    document = Path(make_pdf(tmp_path / "choices.pdf")).read_bytes()
    with running_bridge() as address:
        client = Client(address)
        default_orientation = client.values("orientation-requested-default", 0x23)[0]
        orientations = client.values("orientation-requested-supported", 0x23)
        assert default_orientation in orientations
        default_sides = client.values("sides-default", 0x44)[0]
        assert default_sides in client.values("sides-supported", 0x44)
        assert default_sides == "one-sided"
        default_color = client.values("print-color-mode-default", 0x44)[0]
        modes = client.values("print-color-mode-supported", 0x44)
        assert default_color in modes
        for mode in ("monochrome", "color") if color else ("monochrome",):
            assert mode in modes
            for orientation in orientations:
                collection = client.values("media-col-database", 0x34)[1]
                size = collection["media-size"][1]
                width, height = size["x-dimension"][1], size["y-dimension"][1]
                fields = media_collection(width, height) + (
                    ("print-color-mode", mode, 0x44),
                    ("orientation-requested", orientation, 0x23),
                    ("sides", default_sides, 0x44),
                    ("copies", 2, 0x21),
                )
                header, _ = response_groups(
                    client.send(
                        2,
                        operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                        job_attributes=fields,
                        document=document,
                    )
                )
                assert header[2] == 0
                printed = gdi.jobs[-1]
                expected = (round(width * 72 / 2540), round(height * 72 / 2540))
                if orientation in (4, 5):
                    expected = expected[::-1]
                assert printed.last_page.size == expected
                assert printed.sheets == 2
                red, green, blue = printed.page_colors[0]
                assert (red > green == blue) if mode == "color" else (red == green == blue)


@pytest.mark.parametrize(
    "mime",
    ["application/pdf", "image/jpeg", "image/png", "image/urf", "image/pwg-raster", "application/octet-stream"],
)
@pytest.mark.parametrize("mixed_case", [False, True])
def test_a_client_can_submit_each_declared_document_format_using_the_advertised_encoding(
    running_bridge, print_device, tmp_path, mime, mixed_case
):
    _, gdi, _, _ = print_device
    if mime in ("image/jpeg", "image/png"):
        encoded = io.BytesIO()
        with Image.new("RGB", (12, 16), "red") as image:
            image.save(encoded, format="JPEG" if mime == "image/jpeg" else "PNG")
        document = encoded.getvalue()
    elif mime in ("image/urf", "image/pwg-raster"):
        document = raster_file("URF" if mime == "image/urf" else "PWG", body=b"\x1f\x1f\x00")
    else:
        document = Path(make_pdf(tmp_path / "input.pdf")).read_bytes()
    with running_bridge() as address:
        client = Client(address)
        formats = client.values("document-format-supported", 0x49)
        selected = next(value for value in formats if value.lower() == mime)
        if mixed_case:
            selected = selected.swapcase()
        compression = next(value for value in client.values("compression-supported", 0x44) if value == "none")
        header, created = response_groups(
            client.send(
                2,
                operation_attributes=(("document-format", selected, 0x49), ("compression", compression, 0x44)),
                document=document,
            )
        )
        assert header[2] == 0
        assert created[2]["job-state"] == (0x23, [3])
        assert gdi.jobs[0].state == "queued"
        red, green, blue = gdi.jobs[0].page_colors[0]
        assert (red == green == blue == 0) if mime in ("image/urf", "image/pwg-raster") else (red > green == blue)


def test_a_client_can_reuse_a_persisted_job_template_to_print_the_same_output(running_bridge, print_device, tmp_path):
    windows, gdi, _, _ = print_device
    windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
    windows.printers["Canon"].PrintQuality = 144
    windows.printers["Canon"].YResolution = 144
    document = Path(make_pdf(tmp_path / "reprint.pdf")).read_bytes()
    database = tmp_path / "reprint.sqlite3"
    with running_bridge(path=database) as address:
        client = Client(address)
        default = client.values("media-default", 0x44)[0]
        medium = next(value for value in client.values("media-supported", 0x44) if value != default)
        header, created = response_groups(
            client.send(
                2,
                job_attributes=(
                    ("media", medium, 0x44),
                    ("copies", 2, 0x21),
                    ("orientation-requested", 4, 0x23),
                    ("print-color-mode", "monochrome", 0x44),
                    ("overrides", b"", 0x34),
                    ("", "pages", 0x4A),
                    ("", struct.pack("!ii", 1, 1), 0x33),
                    ("", "document-numbers", 0x4A),
                    ("", struct.pack("!ii", 2, 2), 0x33),
                    ("", "print-color-mode", 0x4A),
                    ("", "color", 0x44),
                    ("", b"", 0x37),
                ),
                document=document,
            )
        )
        assert header[2] == 0
        job_uri = created[2]["job-uri"][1][0]
    with running_bridge(path=database) as address:
        client = Client(address)
        header, stored = response_groups(
            client.send(
                9,
                job_uri=job_uri,
                operation_attributes=(("requested-attributes", "job-template", 0x44),),
            )
        )
        assert header[2] == 0
        template = []
        for name in (
            "copies",
            "media",
            "orientation-requested",
            "print-color-mode",
            "printer-resolution",
            "print-quality",
            "finishings",
            "sides",
            "output-bin",
            "multiple-document-handling",
        ):
            tag, values = stored[2][name]
            assert len(values) == 1
            value = struct.pack("!iiB", *values[0]) if name == "printer-resolution" else values[0]
            template.append((name, value, tag))
        template.append(("overrides", b"", 0x34))
        for name, (tag, value) in stored[2]["overrides"][1][0].items():
            template.extend((("", name, 0x4A), ("", struct.pack("!ii", *value) if tag == 0x33 else value, tag)))
        template.append(("", b"", 0x37))
        header, _ = response_groups(
            client.send(
                2,
                operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                job_attributes=template,
                document=document,
            )
        )
        assert header[2] == 0
    assert len(gdi.jobs) == 2
    for printed in gdi.jobs:
        assert printed.sheets == 2
        assert printed.last_page.size == (850, 567)
        red, green, blue = printed.page_colors[0]
        assert red == green == blue
