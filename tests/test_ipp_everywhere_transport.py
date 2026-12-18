"""Client-visible HTTP and attribute negotiation required by Everywhere."""

import http.client
import socket

import pytest

from airprint import server
from tests.ipp_wire import response_groups
from tests.test_ipp_behavior import _post
from tests.test_ipp_conformance import packet
from tests.test_ipp_conformance import running_bridge as running_bridge
from tests.test_printing_behavior import print_device as print_device


@pytest.mark.parametrize("host", [None, "", "user@printer", "printer:70000", "printer/path"])
def test_invalid_http_host_is_rejected_before_an_ipp_operation(running_bridge, host):
    with running_bridge() as address:
        connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
        try:
            data = packet(11)
            connection.putrequest("POST", "/ipp/print", skip_host=True)
            if host is not None:
                connection.putheader("Host", host)
            connection.putheader("Content-Length", str(len(data)))
            connection.endheaders(data)
            response = connection.getresponse()
            response.read()
            assert response.status == 400
        finally:
            connection.close()


def test_ipp_results_are_not_cacheable_and_the_information_page_can_be_revalidated(running_bridge):
    with running_bridge() as address:
        connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
        try:
            connection.request("POST", "/ipp/print", packet(11))
            result = connection.getresponse()
            assert response_groups(result.read())[0][2] == 0
            assert result.getheader("Cache-Control") == "no-cache"
            connection.request("GET", "/")
            page = connection.getresponse()
            assert page.status == 200 and b"Canon" in page.read()
            modified = page.getheader("Last-Modified")
            assert modified is not None
            connection.request("GET", "/", headers={"If-Modified-Since": modified})
            cached = connection.getresponse()
            assert cached.status == 304 and cached.read() == b""
            connection.request("GET", "/", headers={"If-Modified-Since": "Thu, 01 Jan 1970 00:00:00 GMT"})
            changed = connection.getresponse()
            assert changed.status == 200 and b"Canon" in changed.read()
        finally:
            connection.close()


@pytest.mark.parametrize(
    "condition,status",
    [
        ("not-a-date", 200),
        ("Sun Nov  6 08:49:37 1994", 304),
        ("Sun, 06 Nov 1994 10:49:37 +0300", 200),
    ],
)
def test_conditional_get_preserves_the_original_modification_time_and_utc_semantics(
    running_bridge, monkeypatch, condition, status
):
    now = [784111777.0]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    with running_bridge() as address:
        connection = http.client.HTTPConnection(address[0], address[1], timeout=3)
        try:
            connection.request("GET", "/")
            first = connection.getresponse()
            first.read()
            modified = first.getheader("Last-Modified")
            assert modified == "Sun, 06 Nov 1994 08:49:37 GMT"
            now[0] += 86400
            connection.request("GET", "/", headers={"If-Modified-Since": condition})
            later = connection.getresponse()
            assert later.status == status
            assert later.getheader("Last-Modified") == modified
            assert bool(later.read()) == (status == 200)
            connection.request("OPTIONS", "*")
            options = connection.getresponse()
            assert options.status == 200 and options.read() == b""
            assert {method.strip() for method in options.getheader("Allow", "").split(",")} == {
                "GET",
                "POST",
                "OPTIONS",
            }
        finally:
            connection.close()


def test_http_10_clients_do_not_need_a_host_header(running_bridge):
    with running_bridge() as address, socket.create_connection(address, timeout=3) as connection:
        connection.sendall(b"GET / HTTP/1.0\r\n\r\n")
        response = http.client.HTTPResponse(connection)
        response.begin()
        assert response.status == 200 and b"Canon" in response.read()


@pytest.mark.parametrize("selection", [None, "all", "printer-description", "job-template"])
def test_large_media_database_is_only_returned_when_a_client_explicitly_requests_it(running_bridge, selection):
    fields = () if selection is None else (("requested-attributes", selection, 0x44),)
    with running_bridge() as address:
        header, groups = response_groups(_post(address, packet(11, operation_attributes=fields)))
        assert header[2] == 0 and "media-col-database" not in groups.get(4, {})
        explicit = (
            ("requested-attributes", selection or "all", 0x44),
            ("", "media-col-database", 0x44),
        )
        header, groups = response_groups(_post(address, packet(11, operation_attributes=explicit)))
        assert header[2] == 0
        assert groups[4]["media-col-database"][1][0]["media-size"][1]["x-dimension"] == (0x21, 21000)


def test_a_client_can_retrieve_only_print_settings_and_reject_an_unsupported_pdl(running_bridge):
    with running_bridge() as address:
        header, groups = response_groups(
            _post(address, packet(11, operation_attributes=(("requested-attributes", "job-template", 0x44),)))
        )
        assert header[2] == 0
        settings = groups.get(4, {})
        assert settings.get("copies-default") == (0x21, [1])
        assert settings.get("sides-supported") == (0x44, ["one-sided"])
        assert "printer-name" not in settings
        unsupported, _ = response_groups(
            _post(address, packet(11, operation_attributes=(("document-format", "application/postscript", 0x49),)))
        )
        assert unsupported[2] == 0x040A
