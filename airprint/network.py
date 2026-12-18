"""Select and format local IPv4/IPv6 endpoints."""

import ipaddress
import logging
import socket
import uuid

import ifaddr

logger = logging.getLogger("airprint_bridge")


def socket_host(host: str, scope: int = 0) -> str:
    address = ipaddress.ip_address(host.partition("%")[0])
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        if address.is_link_local:
            if scope <= 0:
                raise ValueError("An IPv6 link-local endpoint requires a positive interface scope")
            return f"{address}%{scope}"
    return str(address)


def _adapter_addresses(adapter: ifaddr.Adapter) -> tuple[str, ...]:
    addresses = []
    for entry in adapter.ips:
        value = entry.ip
        if isinstance(value, str):
            addresses.append(socket_host(value))
        else:
            addresses.append(socket_host(value[0], value[2] or adapter.index or 0))
    return tuple(dict.fromkeys(addresses))


def interface_addresses(host: str) -> tuple[str, ...]:
    host = str(ipaddress.ip_address(host))
    for adapter in ifaddr.get_adapters():
        addresses = _adapter_addresses(adapter)
        if host in addresses:
            return tuple(dict.fromkeys((host, *addresses)))
    logger.warning("Selected address %s no longer belongs to a local adapter; advertising only that address", host)
    return (host,)


def server_bindings(addresses: tuple[str, ...]) -> tuple[str, ...]:
    families = {":" in address for address in addresses}
    if True not in families:
        return ("0.0.0.0",)
    if socket.has_dualstack_ipv6() or False not in families:
        return ("::",)
    return ("::", "0.0.0.0")


def uri_authority(host: str, port: int) -> str:
    if ":" in host:
        return f"[{host.replace('%', '%25')}]:{port}"
    return f"{host}:{port}"


def administration_url(host: str, port: int, tls_enabled: bool) -> str:
    return f"{'https' if tls_enabled else 'http'}://{uri_authority(host, port)}/"


def dns_label(value: str) -> str:
    """Reserve DNS-SD conflict suffix space without splitting UTF-8 characters."""
    return value.encode("utf-8")[:60].decode("utf-8", errors="ignore")


def mdns_hostname(hostname: str) -> str:
    label = dns_label(hostname.translate(str.maketrans(" /\\.", "----")))
    try:
        label = label.encode("idna").decode("ascii")
    except UnicodeEncodeError as error:
        if error.reason != "label too long":
            raise
        label = f"airprint-{uuid.uuid5(uuid.NAMESPACE_DNS, hostname).hex}"
        logger.warning("Internationalized mDNS label for %s exceeds DNS limits; using stable alias %s", hostname, label)
    return label + ".local"


def _route_address(family: socket.AddressFamily, destination: str) -> str:
    sock = socket.socket(family, socket.SOCK_DGRAM)
    try:
        sock.connect((destination, 80))
        address = sock.getsockname()
        return socket_host(address[0], address[3] if family == socket.AF_INET6 else 0)
    finally:
        sock.close()


def _interface_address() -> str:
    for adapter in ifaddr.get_adapters():
        for address in _adapter_addresses(adapter):
            ip = ipaddress.ip_address(address)
            if not (ip.is_loopback or ip.is_unspecified):
                return address
    logger.warning("No LAN address is available; using loopback")
    return "127.0.0.1"


def get_local_ip() -> str:
    address = ""
    for family, destination in ((socket.AF_INET, "8.8.8.8"), (socket.AF_INET6, "2001:4860:4860::8888")):
        try:
            address = _route_address(family, destination)
            break
        except OSError:
            logger.debug(
                "Could not select an IPv%d routed interface", 4 if family == socket.AF_INET else 6, exc_info=True
            )
    address = address or _interface_address()
    logger.info("Detected local IP address: %s", address)
    return address
