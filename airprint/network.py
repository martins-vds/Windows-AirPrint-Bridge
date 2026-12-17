"""Select the local IPv4 interface used to reach the LAN."""

import logging
import socket

logger = logging.getLogger("airprint_bridge")


def get_local_ip() -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        address: str = sock.getsockname()[0]
    except OSError:
        logger.debug("Could not select a LAN interface; using loopback", exc_info=True)
        address = "127.0.0.1"
    finally:
        sock.close()
    logger.info("Detected local IP address: %s", address)
    return address
