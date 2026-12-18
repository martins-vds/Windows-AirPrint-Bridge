"""A routed documentation-only LAN plus real loopback TCP, with no external traffic."""

import errno
import operator
import socket


class OfflineSocket(socket.socket):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.source_address: str | None = None

    def connect(self, address):
        if self.fileno() == -1:
            return super().connect(address)
        if self.type == socket.SOCK_DGRAM:
            packed = socket.inet_pton(self.family, address[0])
            if self.family == socket.AF_INET6:
                raise OSError(errno.ENETUNREACH, "The offline routed LAN has no IPv6 route")
            port = operator.index(address[1])
            if not 0 <= port <= 65535:
                raise OverflowError("connect(): port must be 0-65535")
            self.source_address = "127.0.0.1" if packed[0] == 127 else "192.0.2.10"
            return None
        if address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(errno.ENETUNREACH, "No route in the offline test network")
        return super().connect(address)

    def getsockname(self):
        if self.source_address is not None and self.fileno() != -1:
            return self.source_address, 49152
        return super().getsockname()

    def sendto(self, data, *arguments):
        if arguments[-1][0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(errno.ENETUNREACH, "No route in the offline test network")
        return super().sendto(data, *arguments)
