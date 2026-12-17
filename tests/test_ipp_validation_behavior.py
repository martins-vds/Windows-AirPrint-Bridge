"""Job validation and substitutions observed by clients and the print device."""

from pathlib import Path

import pytest

from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import media_collection, packet
from tests.test_ipp_conformance import pdf_document as pdf_document
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import make_pdf
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("operation", [2, 4])
@pytest.mark.parametrize("fidelity", [False, True])
def test_color_requests_on_a_monochrome_driver_are_rejected_or_explicitly_substituted(
    running_bridge, print_device, tmp_path, operation, fidelity
):
    windows, gdi, _, _ = print_device
    windows.color = 0
    windows.printers["Canon"].Color = 1
    document = Path(make_pdf(tmp_path / "color.pdf")).read_bytes()
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    operation,
                    operation_attributes=(("ipp-attribute-fidelity", fidelity, 0x22),),
                    job_attributes=(("print-color-mode", "color", 0x44),),
                    document=document if operation == 2 else b"",
                ),
            )
        )
        assert header[2] == (0x040B if fidelity else 1)
        assert groups[5]["print-color-mode"] == (0x44, ["color"])
        if fidelity or operation == 4:
            assert not windows.jobs
            assert not gdi.jobs
        else:
            red, green, blue = gdi.jobs[0].page_colors[0]
            assert red == green == blue


@pytest.mark.parametrize(
    "members",
    [
        (("", "media-size", 0x4A), ("", "iso_a4_210x297mm", 0x44), ("", b"", 0x37)),
        (
            ("", "media-size", 0x4A),
            ("", b"", 0x34),
            ("", "x-dimension", 0x4A),
            ("", 21000, 0x21),
            ("", b"", 0x37),
            ("", b"", 0x37),
        ),
        media_collection(21000, 29700)[1:-1] + (("", "media-top-margin", 0x4A), ("", 423, 0x21), ("", b"", 0x37)),
    ],
)
def test_unsupported_collection_settings_are_returned_without_creating_a_job(running_bridge, print_device, members):
    windows, gdi, _, _ = print_device
    fields = (("media-col", b"", 0x34),) + members
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(4, operation_attributes=(("ipp-attribute-fidelity", True, 0x22),), job_attributes=fields),
            )
        )
        assert header[2] == 0x040B
        assert groups[5]["media-col"][0] == 0x34
        assert groups[5]["media-col"][1][0]
        assert not windows.jobs
        assert not gdi.jobs


@pytest.mark.parametrize("fidelity", [False, True])
def test_a_nearby_but_unavailable_media_size_is_not_silently_accepted(running_bridge, print_device, fidelity):
    windows, gdi, _, _ = print_device
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(
                    4,
                    operation_attributes=(("ipp-attribute-fidelity", fidelity, 0x22),),
                    job_attributes=media_collection(21050, 29700),
                ),
            )
        )
        assert header[2] == (0x040B if fidelity else 1)
        size = groups[5]["media-col"][1][0]["media-size"][1]
        assert size["x-dimension"] == (0x21, 21050)
        assert not windows.jobs
        assert not gdi.jobs


def test_close_paper_forms_remain_distinct_and_exact_native_form_selection_wins(running_bridge, print_device, tmp_path):
    windows, gdi, _, _ = print_device
    windows.forms.append((256, {"x": 2105, "y": 2970}, "Wide A4"))
    document = Path(make_pdf(tmp_path / "two-forms.pdf")).read_bytes()
    with running_bridge() as address:
        first, _ = response_groups(_post(address, packet(2, document=document)))
        second, _ = response_groups(
            _post(
                address,
                packet(
                    2,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=media_collection(21050, 29700),
                    document=document,
                ),
            )
        )
        assert first[2] == second[2] == 0
        assert gdi.jobs[0].last_page.size == (round(210 * 72 / 25.4), round(297 * 72 / 25.4))
        assert gdi.jobs[1].last_page.size == (round(210.5 * 72 / 25.4), round(297 * 72 / 25.4))


@pytest.mark.parametrize("mime", ["application/octet-stream", "image/jpeg"])
def test_unrecognized_or_mismatched_document_formats_are_rejected_before_job_admission(
    running_bridge, print_device, pdf_document, mime, caplog
):
    windows, gdi, _, _ = print_device
    document = b"This is not a printable document" if mime == "application/octet-stream" else pdf_document
    with running_bridge() as address:
        header, _ = response_groups(
            _post(address, packet(2, operation_attributes=(("document-format", mime, 0x49),), document=document))
        )
        assert header[2] == (0x040A if mime == "application/octet-stream" else 0x0411)
        assert not windows.jobs
        assert not gdi.jobs
        assert any(
            record.levelname == "WARNING" and "document" in record.getMessage().lower() for record in caplog.records
        )
        _, history = response_groups(_post(address, packet(10, operation_attributes=(("which-jobs", "all", 0x44),))))
        assert 2 not in history


@pytest.mark.parametrize(
    "fields",
    [
        (("copies", 1, 0x21), ("", 2, 0x21)),
        media_collection(21000, 29700)[:4] + (("", "21000", 0x44),) + media_collection(21000, 29700)[5:],
        media_collection(21000, 29700)[:5] + (("", 21100, 0x21),) + media_collection(21000, 29700)[5:],
    ],
)
def test_ambiguous_or_mistyped_job_settings_are_not_silently_coerced(running_bridge, fields):
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(4, operation_attributes=(("ipp-attribute-fidelity", True, 0x22),), job_attributes=fields),
            )
        )
        assert header[2] == 0x040B
        assert fields[0][0] in groups[5]
        if fields[0][0] == "media-col":
            width = groups[5]["media-col"][1][0]["media-size"][1]["x-dimension"]
            if fields[4][2] == 0x44:
                assert width == (0x44, "21000")
            else:
                assert width == (0x21, [21000, 21100])
        else:
            assert groups[5]["copies"] == (0x21, [1, 2])


def test_an_advertised_media_keyword_selects_the_native_custom_paper(running_bridge, print_device, pdf_document):
    windows, gdi, _, _ = print_device
    windows.forms.append((256, {"x": 1000, "y": 1500}, "Photo"))
    with running_bridge() as address:
        _, printer = response_groups(_post(address, packet(11)))
        keyword = next(name for name in printer[4]["media-supported"][1] if name.endswith("_100x150mm"))
        header, _ = response_groups(
            _post(
                address,
                packet(
                    2,
                    operation_attributes=(("ipp-attribute-fidelity", True, 0x22),),
                    job_attributes=(("media", keyword, 0x44),),
                    document=pdf_document,
                ),
            )
        )
        assert header[2] == 0
        assert gdi.jobs[0].last_page.size == (round(100 * 72 / 25.4), round(150 * 72 / 25.4))


@pytest.mark.parametrize("name", ["job-name", "requesting-user-name"])
@pytest.mark.parametrize("value,status", [("", 0x0400), ("\u00e9" * 127 + "x", 0), ("\u00e9" * 128, 0x0400)])
def test_job_names_and_owners_are_limited_by_utf8_bytes_not_character_count(
    running_bridge, caplog, name, value, status
):
    with running_bridge() as address:
        header, _ = response_groups(_post(address, packet(4, operation_attributes=((name, value, 0x42),))))
        assert header[2] == status
        if status:
            assert any(
                record.levelname == "WARNING" and name in record.getMessage().lower() for record in caplog.records
            )


def test_all_unsupported_settings_are_preserved_in_one_decodable_response(running_bridge):
    fields = (("copies", 0, 0x21), ("sides", "two-sided-long-edge", 0x44))
    with running_bridge() as address:
        header, groups = response_groups(
            _post(
                address,
                packet(4, operation_attributes=(("ipp-attribute-fidelity", True, 0x22),), job_attributes=fields),
            )
        )
        assert header[2] == 0x040B
        assert groups[5] == {"copies": (0x21, [0]), "sides": (0x44, ["two-sided-long-edge"])}
