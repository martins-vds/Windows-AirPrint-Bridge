"""Select one native adapter without losing its IPv6 addresses or interface scope."""

import errno
import socket

import ifaddr
import pytest

from airprint import network
from tests.network_fakes import OfflineSocket


@pytest.fixture
def adapters(monkeypatch):
    interfaces = [
        ifaddr.Adapter(
            "other",
            "Other LAN",
            [ifaddr.IP("198.51.100.10", 24, "Other LAN"), ifaddr.IP(("fe80::10", 0, 15), 64, "Other LAN")],
            15,
        ),
        ifaddr.Adapter(
            "selected",
            "Selected LAN",
            [
                ifaddr.IP("192.0.2.10", 24, "Selected LAN"),
                ifaddr.IP(("2001:db8::10", 0, 0), 64, "Selected LAN"),
                ifaddr.IP(("fe80::10", 0, 12), 64, "Selected LAN"),
            ],
            12,
        ),
    ]
    monkeypatch.setattr(ifaddr, "get_adapters", lambda: interfaces)
    return interfaces


@pytest.mark.parametrize("preferred", ["192.0.2.10", "2001:db8::10", "fe80::10%12"])
def test_selected_interface_includes_both_families_but_not_another_lans_addresses(adapters, preferred):
    addresses = network.interface_addresses(preferred)
    assert addresses[0] == preferred
    assert set(addresses) == {"192.0.2.10", "2001:db8::10", "fe80::10%12"}


def test_link_local_addresses_use_the_native_adapter_index_when_the_address_omits_it(adapters):
    adapters[1].ips[-1] = ifaddr.IP(("fe80::10", 0, 0), 64, "Selected LAN")
    assert "fe80::10%12" in network.interface_addresses("192.0.2.10")


def test_a_disappearing_selected_adapter_is_reported_without_advertising_another_lan(adapters, caplog):
    assert network.interface_addresses("192.0.2.99") == ("192.0.2.99",)
    assert any(
        "192.0.2.99" in message and "adapter" in message.casefold() and "only" in message.casefold()
        for message in caplog.messages
    )


def test_an_oversized_internationalized_hostname_reports_its_published_alias(caplog):
    computer_name = "a" * 50 + "\u00e9.example"
    published = network.mdns_hostname(computer_name)
    assert any(computer_name in message and published.removesuffix(".local") in message for message in caplog.messages)


@pytest.mark.parametrize(
    "host,scope,expected",
    [
        ("192.0.2.10", 0, "192.0.2.10"),
        ("::1", 0, "::1"),
        ("::ffff:192.0.2.10", 0, "192.0.2.10"),
        ("2001:db8::10", 0, "2001:db8::10"),
        ("fe80::10", 12, "fe80::10%12"),
        ("fe80::10", 1, "fe80::10%1"),
    ],
)
def test_native_socket_addresses_keep_usable_scopes_and_normalize_mapped_ipv4(host, scope, expected):
    assert network.socket_host(host, scope) == expected


def test_an_unscoped_link_local_address_is_not_claimed_to_be_a_usable_endpoint():
    with pytest.raises(ValueError, match="scope"):
        network.socket_host("fe80::10", 0)


@pytest.mark.parametrize("index", [None, 0])
def test_native_enumeration_cannot_invent_a_link_local_scope_for_an_adapter_without_an_index(adapters, index):
    adapters[:] = [ifaddr.Adapter("lan", "LAN", [ifaddr.IP(("fe80::10", 0, 0), 64, "LAN")], index)]
    with pytest.raises(ValueError, match="scope"):
        network.interface_addresses("fe80::10")


def test_an_ipv6_only_default_route_is_selected_without_inventing_an_ipv4_address(adapters, monkeypatch):
    allocated = []

    class IPv6Route(OfflineSocket):
        def connect(self, address):
            allocated.append(self)
            socket.inet_pton(self.family, address[0])
            if self.family == socket.AF_INET:
                raise OSError(errno.ENETUNREACH, "IPv4 is disabled")

        def getsockname(self):
            return ("2001:db8::10", 49152, 0, 0)

    monkeypatch.setattr(socket, "socket", IPv6Route)
    assert network.get_local_ip() == "2001:db8::10"
    assert all(connection.fileno() == -1 for connection in allocated)


def test_an_isolated_lan_without_default_routes_uses_its_native_scoped_address(adapters, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="airprint_bridge")
    failures = {
        socket.AF_INET: OSError(errno.ENETUNREACH, "No IPv4 default route"),
        socket.AF_INET6: OSError(errno.ENETUNREACH, "No IPv6 default route"),
    }

    class NoRoute(OfflineSocket):
        def connect(self, address):
            raise failures[self.family]

    adapters[:] = [
        ifaddr.Adapter("lo", "Loopback", [ifaddr.IP("127.0.0.1", 8, "Loopback")], 1),
        ifaddr.Adapter("lan", "Isolated IPv6 LAN", [ifaddr.IP(("fe80::10", 0, 12), 64, "Isolated IPv6 LAN")], 12),
    ]
    monkeypatch.setattr(socket, "socket", NoRoute)
    assert network.get_local_ip() == "fe80::10%12"
    for family, label in ((socket.AF_INET, "ipv4"), (socket.AF_INET6, "ipv6")):
        assert any(
            label in record.getMessage().casefold() and record.exc_info and record.exc_info[1] is failures[family]
            for record in caplog.records
        )
