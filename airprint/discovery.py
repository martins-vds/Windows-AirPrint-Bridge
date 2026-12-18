"""AirPrint primary/subtype discovery with paired registration lifetimes."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable
from typing import Protocol

import zeroconf
from zeroconf import ServiceInfo

from .capabilities import printer_uuid, urf_capabilities
from .network import administration_url, mdns_hostname
from .network import dns_label as _dns_label
from .network import get_local_ip as get_local_ip
from .printers import is_color_printer
from .settings import IPP_PORT, IPP_SERVICE_TYPE, logger

__all__ = ["MDNSAdvertiser", "get_local_ip"]


class _Connection(Protocol):
    def register_service(self, info: ServiceInfo, *, strict: bool) -> object:
        pass

    def unregister_service(self, info: ServiceInfo) -> object:
        pass

    def close(self) -> None:
        pass


def _release(connection: _Connection, info: ServiceInfo) -> None:
    try:
        connection.unregister_service(info)
    except Exception:
        logger.warning("Could not unregister mDNS service %s", info.name, exc_info=True)
    finally:
        try:
            connection.close()
        except Exception:
            logger.warning("Could not close mDNS connection for %s", info.name, exc_info=True)


class MDNSAdvertiser:
    def __init__(
        self,
        printer_name: str,
        host_ip: str,
        port: int = IPP_PORT,
        *,
        zeroconf_factory: Callable[..., _Connection] | None = None,
        secure: bool = False,
        tls_enabled: bool = False,
        addresses: tuple[str, ...] = (),
    ) -> None:
        self._factory = zeroconf_factory or zeroconf.Zeroconf
        self._registrations: list[tuple[_Connection, ServiceInfo]] = []
        self._printer_name = printer_name
        self._host_ip = host_ip
        self._addresses = tuple(dict.fromkeys((host_ip, *addresses)))
        self._port = port
        self._secure = secure
        self._tls_enabled = tls_enabled or secure
        self._service_type = "_ipps._tcp.local." if secure else IPP_SERVICE_TYPE

    def _properties(self, hostname: str) -> dict[str, str]:
        color = is_color_printer(self._printer_name)
        return {
            "txtvers": "1",
            "qtotal": "1",
            "rp": "ipp/print",
            "ty": f"{self._printer_name} ({hostname})",
            "product": f"({self._printer_name})",
            "note": f"AirPrint Bridge on {hostname}",
            "pdl": "application/pdf,image/urf,image/jpeg,image/png,image/pwg-raster",
            "Color": "T" if color else "F",
            "Duplex": "F",
            "adminurl": administration_url(mdns_hostname(hostname), self._port, self._tls_enabled),
            "priority": "50",
            "URF": ",".join(urf_capabilities(color)),
            "UUID": printer_uuid(self._printer_name, hostname),
            "TLS": "1.2" if self._tls_enabled else "none",
        }

    def _service_info(self, service_type: str, hostname: str, properties: dict[str, str]) -> ServiceInfo:
        display = f"{self._printer_name} ({hostname})"
        instance = _dns_label(display.translate(str.maketrans("/\\.", "___")))
        return ServiceInfo(
            type_=service_type,
            name=f"{instance}.{self._service_type}",
            addresses=[ipaddress.ip_address(address.partition("%")[0]).packed for address in self._addresses],
            port=self._port,
            properties=properties,
            server=mdns_hostname(hostname) + ".",
        )

    def _register(self, info: ServiceInfo) -> None:
        connection = self._factory(interfaces=list(self._addresses))
        try:
            connection.register_service(info, strict=False)
        except Exception:
            connection.close()
            raise
        self._registrations.append((connection, info))
        logger.info("Registered mDNS service %s", info.type)

    def register(self) -> None:
        if self._registrations:
            raise RuntimeError("mDNS advertiser is already registered")
        hostname = socket.gethostname()
        properties = self._properties(hostname)
        self._register(self._service_info(self._service_type, hostname, properties))
        try:
            self._register(self._service_info(f"_print._sub.{self._service_type}", hostname, properties))
        except BaseException:
            self.unregister()
            raise
        try:
            subtype = f"_universal._sub.{self._service_type}"
            self._register(self._service_info(subtype, hostname, properties))
        except Exception:
            logger.exception("Failed to register optional AirPrint subtype")

    def unregister(self) -> None:
        registrations, self._registrations = self._registrations, []
        for connection, info in reversed(registrations):
            _release(connection, info)
