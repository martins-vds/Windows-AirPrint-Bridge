"""In-memory Zeroconf connections retaining real ServiceInfo wire metadata."""

import threading

from zeroconf import ServiceInfo, instance_name_from_service_info


class Registration:
    def __init__(self, owner, interfaces):
        self.owner = owner
        self.interfaces = interfaces
        self.registered = {}
        self.info = None
        self.closed = False

    def register_service(self, info, *, strict=True):
        assert isinstance(info, ServiceInfo)
        assert not self.closed
        instance_name_from_service_info(info, strict=strict)
        if info.name in self.registered:
            raise ValueError("Service name already registered on this connection")
        self.info = info
        if info.type in self.owner.fail_register:
            raise OSError("Registration failed")
        self.registered[info.name] = info
        self.owner.ready.set()

    def unregister_service(self, info):
        assert not self.closed
        assert self.registered[info.name] is info
        if info.type in self.owner.fail_unregister:
            raise OSError("Goodbye failed")
        del self.registered[info.name]

    def close(self):
        if self.closed:
            return
        if self.info is not None and self.info.type in self.owner.fail_close:
            raise OSError("Close failed")
        self.registered.clear()
        self.closed = True


class Discovery:
    def __init__(self):
        self.connections = []
        self.fail_register = set()
        self.fail_unregister = set()
        self.fail_close = set()
        self.ready = threading.Event()

    def __call__(self, *, interfaces):
        connection = Registration(self, interfaces)
        self.connections.append(connection)
        return connection

    @property
    def services(self):
        return [info for connection in self.connections for info in connection.registered.values()]
