"""AirPrint primary/subtype discovery with paired registration lifetimes."""

from __future__ import annotations

import socket
from collections.abc import Callable
from typing import Protocol

import zeroconf
from zeroconf import ServiceInfo

from .capabilities import printer_uuid, urf_capabilities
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


def _dns_label(value: str) -> str:
    """Truncate a DNS label without splitting UTF-8 characters."""
    return value.encode("utf-8")[:60].decode("utf-8", errors="ignore")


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
    ) -> None:
        self._factory = zeroconf_factory or zeroconf.Zeroconf
        self._registrations: list[tuple[_Connection, ServiceInfo]] = []
        self._printer_name = printer_name
        self._host_ip = host_ip
        self._port = port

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
            "adminurl": f"http://{self._host_ip}:{self._port}/",
            "priority": "50",
            "URF": ",".join(urf_capabilities(color)),
            "UUID": printer_uuid(self._printer_name, hostname),
            "TLS": "none",
        }

    def _service_info(self, service_type: str, hostname: str, properties: dict[str, str]) -> ServiceInfo:
        display = f"{self._printer_name} ({hostname})"
        instance = _dns_label(display.translate(str.maketrans("/\\.", "___")))
        host = _dns_label(hostname.translate(str.maketrans(" /\\.", "----")))
        return ServiceInfo(
            type_=service_type,
            name=f"{instance}.{IPP_SERVICE_TYPE}",
            addresses=[socket.inet_aton(self._host_ip)],
            port=self._port,
            properties=properties,
            server=f"{host}.local.",
        )

    def _register(self, info: ServiceInfo) -> None:
        connection = self._factory(interfaces=[self._host_ip])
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
        self._register(self._service_info(IPP_SERVICE_TYPE, hostname, properties))
        try:
            subtype = f"_universal._sub.{IPP_SERVICE_TYPE}"
            self._register(self._service_info(subtype, hostname, properties))
        except Exception:
            logger.exception("Failed to register optional AirPrint subtype")

    def unregister(self) -> None:
        registrations, self._registrations = self._registrations, []
        for connection, info in reversed(registrations):
            _release(connection, info)
