"""Shared configuration and logging for the bridge."""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from .limits import ResourceLimits

VERSION: str = "1.5.0"
IPP_PORT: int = 631
IPP_SERVICE_TYPE: str = "_ipp._tcp.local."

# IPP binary protocol constants
IPP_VERSION_MAJOR: int = 1
IPP_VERSION_MINOR: int = 1

# IPP operation IDs we handle
IPP_OP_PRINT_JOB: int = 0x0002
IPP_OP_VALIDATE_JOB: int = 0x0004
IPP_OP_CANCEL_JOB: int = 0x0008
IPP_OP_GET_JOB_ATTRIBUTES: int = 0x0009
IPP_OP_GET_JOBS: int = 0x000A
IPP_OP_GET_PRINTER_ATTRIBUTES: int = 0x000B

# IPP status codes
IPP_STATUS_OK: int = 0x0000
IPP_STATUS_OK_IGNORED: int = 0x0001
IPP_STATUS_BAD_REQUEST: int = 0x0400
IPP_STATUS_TOO_LARGE: int = 0x0408
IPP_STATUS_NOT_FOUND: int = 0x0406
IPP_STATUS_INTERNAL_ERROR: int = 0x0500

# IPP attribute tags
IPP_TAG_OPERATION: int = 0x01
IPP_TAG_JOB: int = 0x02
IPP_TAG_END: int = 0x03
IPP_TAG_PRINTER: int = 0x04
IPP_TAG_UNSUPPORTED: int = 0x05

# IPP value tags
IPP_TAG_INTEGER: int = 0x21
IPP_TAG_BOOLEAN: int = 0x22
IPP_TAG_ENUM: int = 0x23
IPP_TAG_RANGE: int = 0x33
IPP_TAG_BEG_COLLECTION: int = 0x34
IPP_TAG_END_COLLECTION: int = 0x37
IPP_TAG_TEXT: int = 0x41
IPP_TAG_NAME: int = 0x42
IPP_TAG_KEYWORD: int = 0x44
IPP_TAG_URI: int = 0x45
IPP_TAG_URISCHEME: int = 0x46
IPP_TAG_CHARSET: int = 0x47
IPP_TAG_LANGUAGE: int = 0x48
IPP_TAG_MIMETYPE: int = 0x49
IPP_TAG_MEMBER_ATTR_NAME: int = 0x4A

# File‑type magic bytes
MAGIC_PDF: bytes = b"%PDF"
MAGIC_JPEG: bytes = b"\xff\xd8\xff"
MAGIC_PNG: bytes = b"\x89PNG"
MAGIC_URF: bytes = b"UNIRAST"  # Apple Raster (URF) format
MAGIC_PWG: bytes = b"RaS2"  # PWG Raster format

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------
# When frozen by PyInstaller, __file__ resolves to a temp _MEIXXXXXX dir.
# Use the executable's directory instead so logs persist across restarts.
if getattr(sys, "frozen", False):
    _app_dir = Path(sys.executable).resolve().parent
else:
    _app_dir = Path(__file__).resolve().parents[1]

LOG_FILE: str = str(_app_dir / "airprint_bridge.log")

logger = logging.getLogger("airprint_bridge")
logger.setLevel(logging.DEBUG)


def create_log_handler(path: str, limits: ResourceLimits) -> RotatingFileHandler:
    handler = RotatingFileHandler(
        path, maxBytes=limits.log_max_bytes, backupCount=limits.log_backup_count, encoding="utf-8", delay=True
    )
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s  [%(levelname)-8s]  %(name)s  %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    return handler


_file_handler = create_log_handler(LOG_FILE, ResourceLimits())
logger.addHandler(_file_handler)


def configure_logging(limits: ResourceLimits) -> None:
    _file_handler.acquire()
    try:
        _file_handler.maxBytes = limits.log_max_bytes
        _file_handler.backupCount = limits.log_backup_count
    finally:
        _file_handler.release()


# Prevent any output to stdout/stderr (headless-safe for pythonw.exe)
logging.getLogger().handlers = []

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
CONFIG_FILE: Path = _app_dir / "config.json"


def job_state_path() -> Path:
    return CONFIG_FILE.with_name("jobs.sqlite3")


_CONFIG_DEFAULTS: dict[str, Any] = {
    **asdict(ResourceLimits()),
    "printer_name": "",
    "max_render_dpi": 300,
    "reverse_page_order": False,
    "auto_rotate_to_fit": False,
    "tls_certificate_file": "",
    "tls_private_key_file": "",
    "printer_organization": "",
    "printer_organizational_unit": "",
    "printer_geo_location": "",
    "printer_media_ready": None,
    "printer_identification": None,
    "pages_per_minute": None,
    "pages_per_minute_color": None,
}


def load_config() -> dict[str, Any]:
    """Load config.json, creating it with defaults if it doesn't exist."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                user_config = json.load(f)
            merged = {**_CONFIG_DEFAULTS, **user_config}
            logger.debug("Loaded configuration from %s: %s", CONFIG_FILE, merged)
            return merged
        except Exception:
            logger.exception("Failed to load config.json, using defaults")
    else:
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(_CONFIG_DEFAULTS, f, indent=4)
            logger.info("Created default config.json at %s", CONFIG_FILE)
        except Exception:
            logger.warning("Could not create default config.json: %s", CONFIG_FILE, exc_info=True)
    return dict(_CONFIG_DEFAULTS)
