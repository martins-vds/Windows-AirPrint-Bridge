"""Discovery metadata and resource ownership as observed by an mDNS client."""

import logging
import socket

import ifaddr
import pytest

from airprint.discovery import MDNSAdvertiser, get_local_ip
from tests.discovery_fakes import Discovery
from tests.network_fakes import OfflineSocket

PRIMARY = "_ipp._tcp.local."
SUBTYPE = "_universal._sub._ipp._tcp.local."
EVERYWHERE = "_print._sub._ipp._tcp.local."


@pytest.mark.parametrize("color", [False, True])
def test_primary_and_airprint_subtype_describe_same_printer(printer_system, monkeypatch, color, caplog):
    printer_system[0].color = int(color)
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    discovery = Discovery()
    advertiser = MDNSAdvertiser("Canon", "192.0.2.10", 1631, zeroconf_factory=discovery)
    advertiser.register()
    assert {info.type for info in discovery.services} == {PRIMARY, SUBTYPE, EVERYWHERE}
    for info in discovery.services:
        assert info.name == "Canon (workstation)._ipp._tcp.local."
        assert info.server == "workstation.local."
        assert info.addresses == [socket.inet_aton("192.0.2.10")]
        assert info.port == 1631
        assert info.properties == {
            b"txtvers": b"1",
            b"qtotal": b"1",
            b"rp": b"ipp/print",
            b"ty": b"Canon (workstation)",
            b"product": b"(Canon)",
            b"note": b"AirPrint Bridge on workstation",
            b"pdl": b"application/pdf,image/urf,image/jpeg,image/png,image/pwg-raster",
            b"Color": b"T" if color else b"F",
            b"Duplex": b"F",
            b"adminurl": b"http://workstation.local:1631/",
            b"priority": b"50",
            b"URF": b"W8,SRGB24,V1.4,RS300-600,DM1" if color else b"W8,V1.4,RS300-600,DM1",
            b"UUID": b"4077850b-e284-5713-8a90-2d85e79c98d1",
            b"TLS": b"none",
        }
    assert all(connection.interfaces == ["192.0.2.10"] for connection in discovery.connections)
    advertiser.unregister()
    advertiser.unregister()
    assert not discovery.services
    assert all(connection.closed for connection in discovery.connections)
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_discovery_uses_valid_single_labels_for_network_printer_names(printer_system, monkeypatch):
    spooler, _, _ = printer_system
    name = "\\\\print-server\\Canon.MX530 " + "Office " * 15
    spooler.printers[name] = spooler.printers["Canon"]
    monkeypatch.setattr(socket, "gethostname", lambda: "WORKSTATION.corp.example")
    discovery = Discovery()
    advertiser = MDNSAdvertiser(name, "192.0.2.10", zeroconf_factory=discovery)
    advertiser.register()
    for info in discovery.services:
        label = info.name.removesuffix("." + PRIMARY)
        assert len(label.encode("utf-8")) <= 63
        assert not set("./\\") & set(label)
        assert info.server == "WORKSTATION-corp-example.local."
        assert info.port == 631
        assert info.properties[b"product"] == f"({name})".encode()
    advertiser.unregister()


@pytest.mark.parametrize(
    "name,hostname",
    [
        ("\u0424\u043e\u0442\u043e\u043f\u0440\u0438\u043d\u0442\u0435\u0440 " * 7, "workstation"),
        ("Canon", "\u00e9" * 40),
    ],
    ids=["long-printer", "long-hostname"],
)
def test_non_ascii_names_fit_dns_byte_limits_without_splitting_utf8(printer_system, monkeypatch, name, hostname):
    spooler, _, _ = printer_system
    spooler.printers[name] = spooler.printers["Canon"]
    monkeypatch.setattr(socket, "gethostname", lambda: hostname)
    discovery = Discovery()
    advertiser = MDNSAdvertiser(name, "192.0.2.10", zeroconf_factory=discovery)
    advertiser.register()
    try:
        assert {info.type for info in discovery.services} == {PRIMARY, SUBTYPE, EVERYWHERE}
        for info in discovery.services:
            instance = info.name.removesuffix("." + PRIMARY)
            host = info.server.removesuffix(".local.")
            assert 0 < len(instance.encode("utf-8")) <= 63
            assert 0 < len(host.encode("utf-8")) <= 63
            assert "\ufffd" not in instance + host
            assert f"{name} ({hostname})".startswith(instance)
            assert hostname.startswith(host.encode("ascii").decode("idna"))
            assert info.properties[b"product"] == f"({name})".encode()
    finally:
        advertiser.unregister()


def test_failed_primary_registration_closes_connection_and_propagates(printer_system):
    discovery = Discovery()
    discovery.fail_register.add(PRIMARY)
    advertiser = MDNSAdvertiser("Canon", "192.0.2.10", zeroconf_factory=discovery)
    with pytest.raises(OSError, match="Registration failed"):
        advertiser.register()
    advertiser.unregister()
    assert not discovery.services
    assert all(connection.closed for connection in discovery.connections)


def test_subtype_failure_keeps_primary_discoverable_and_is_reported(printer_system, caplog):
    discovery = Discovery()
    discovery.fail_register.add(SUBTYPE)
    advertiser = MDNSAdvertiser("Canon", "192.0.2.10", zeroconf_factory=discovery)
    advertiser.register()
    assert {info.type for info in discovery.services} == {PRIMARY, EVERYWHERE}
    assert "failed to register optional airprint subtype" in caplog.text.casefold()
    advertiser.unregister()
    assert all(connection.closed for connection in discovery.connections)


@pytest.mark.parametrize("failure", ["fail_unregister", "fail_close"])
def test_cleanup_failure_is_reported_without_leaking_other_connections(printer_system, caplog, failure):
    discovery = Discovery()
    getattr(discovery, failure).add(PRIMARY)
    advertiser = MDNSAdvertiser("Canon", "192.0.2.10", zeroconf_factory=discovery)
    advertiser.register()
    primary = next(info for info in discovery.services if info.type == PRIMARY)
    advertiser.unregister()
    assert all(connection.closed for connection in discovery.connections if connection.info.type == SUBTYPE)
    assert "could not" in caplog.text.casefold()
    assert not discovery.services
    errors = [record for record in caplog.records if record.exc_info]
    assert len(errors) == 1
    assert primary.name in errors[0].getMessage()
    assert errors[0].exc_info is not None and isinstance(errors[0].exc_info[1], OSError)
    assert str(errors[0].exc_info[1]) == ("Goodbye failed" if failure == "fail_unregister" else "Close failed")


def test_duplicate_registration_is_rejected_without_losing_existing_services(printer_system):
    discovery = Discovery()
    advertiser = MDNSAdvertiser("Canon", "192.0.2.10", zeroconf_factory=discovery)
    advertiser.register()
    with pytest.raises(RuntimeError, match="already registered"):
        advertiser.register()
    assert {info.type for info in discovery.services} == {PRIMARY, SUBTYPE, EVERYWHERE}
    advertiser.unregister()
    advertiser.register()
    advertiser.unregister()
    assert all(connection.closed for connection in discovery.connections)


@pytest.mark.parametrize("unreachable,expected", [(False, "192.0.2.10"), (True, "127.0.0.1")])
def test_route_selection_always_closes_udp_socket(monkeypatch, caplog, unreachable, expected):
    allocated = []

    class RouteSocket(OfflineSocket):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            allocated.append(self)

        def connect(self, address):
            if unreachable:
                raise OSError("No route")
            return super().connect(address)

    monkeypatch.setattr(socket, "socket", RouteSocket)
    if unreachable:
        monkeypatch.setattr(ifaddr, "get_adapters", lambda: [])
    caplog.set_level(logging.DEBUG)
    assert get_local_ip() == expected
    assert allocated and all(route.fileno() == -1 for route in allocated)
    messages = [record.getMessage().casefold() for record in caplog.records]
    assert any("local ip" in message and expected in message for message in messages)
    errors = [record for record in caplog.records if record.exc_info]
    if unreachable:
        assert "loopback" in caplog.text.casefold()
        assert errors
        assert all(record.exc_info is not None and str(record.exc_info[1]) == "No route" for record in errors)
    else:
        assert not errors


@pytest.mark.parametrize("secure", [False, True])
def test_dns_sd_publishes_both_address_families_and_one_canonical_tls_administration_url(
    printer_system, monkeypatch, secure
):
    monkeypatch.setattr(socket, "gethostname", lambda: "workstation")
    discovery = Discovery()
    advertiser = MDNSAdvertiser(
        "Canon",
        "192.0.2.10",
        1631,
        secure=secure,
        tls_enabled=True,
        addresses=("192.0.2.10", "2001:db8::10", "fe80::10%12"),
        zeroconf_factory=discovery,
    )
    advertiser.register()
    try:
        for info in discovery.services:
            assert set(info.parsed_addresses()) == {"192.0.2.10", "2001:db8::10", "fe80::10"}
            assert info.properties[b"adminurl"] == b"https://workstation.local:1631/"
        assert all(
            connection.interfaces == ["192.0.2.10", "2001:db8::10", "fe80::10%12"]
            for connection in discovery.connections
        )
    finally:
        advertiser.unregister()
