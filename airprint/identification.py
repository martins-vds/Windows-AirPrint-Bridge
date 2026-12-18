"""Opt-in physical identification through an operator-installed notifier."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from .requests import IPPError, Request, encode_field
from .settings import logger

_ACTIONS = frozenset({"display", "flash", "sound", "speak"})


def _arguments(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("printer_identification command and actions must be nonempty string lists")
    if any(not isinstance(item, str) for item in value):
        raise ValueError("printer_identification command and actions must contain strings")
    return tuple(value)


def _command(value: object) -> tuple[str, ...]:
    command = _arguments(value)
    executable = Path(command[0])
    if not executable.is_absolute() or not executable.is_file():
        raise ValueError("printer_identification command requires an existing absolute executable path")
    return command


def _actions(value: object) -> tuple[str, ...]:
    actions = _arguments(value)
    if not set(actions) <= _ACTIONS or len(set(actions)) != len(actions):
        raise ValueError("printer_identification actions must be distinct display, flash, sound, or speak values")
    return actions


def _message(request: Request, printer: str) -> str:
    default = f"Identify {printer}".encode()[:127].decode("utf-8", errors="ignore")
    message = request.text("message", 0x41, default=default)
    if len(message.encode("utf-8")) > 127:
        raise IPPError(0x0400, "Identify-Printer message exceeds 127 UTF-8 bytes")
    return message


@dataclass
class Identification:
    command: tuple[str, ...]
    actions: tuple[str, ...]
    clock: Callable[[], float] = time.monotonic
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _available_at: float = field(default=float("-inf"), init=False, repr=False)

    @classmethod
    def from_config(
        cls, config: Mapping[str, object], *, clock: Callable[[], float] = time.monotonic
    ) -> Identification | None:
        specification = config.get("printer_identification")
        if specification is None:
            return None
        if not isinstance(specification, dict) or set(specification) != {"command", "actions"}:
            raise ValueError("printer_identification requires command and actions, or null")
        return cls(_command(specification["command"]), _actions(specification["actions"]), clock)

    def _requested_actions(self, request: Request) -> tuple[str, ...]:
        values = request.values("identify-actions", 0x44)
        selected = tuple(value.text() for value in values) or self.actions
        if not set(selected) <= set(self.actions):
            raise IPPError(
                0x040B, "Unsupported identification action", b"\x05" + encode_field("identify-actions", values)
            )
        return selected

    def identify(self, request: Request, printer: str) -> None:
        actions, message = self._requested_actions(request), _message(request, printer)
        if not self._lock.acquire(blocking=False):
            raise IPPError(0x0507, "Identification is already in progress")
        try:
            now = self.clock()
            if now < self._available_at:
                raise IPPError(0x0507, "Identification is limited to once every five seconds")
            self._available_at = now + 5
            self._run(actions, message, printer)
        finally:
            self._lock.release()

    def _run(self, actions: tuple[str, ...], message: str, printer: str) -> None:
        environment = {
            **os.environ,
            "AIRPRINT_PRINTER": printer,
            "AIRPRINT_IDENTIFY_ACTIONS": ",".join(actions),
            "AIRPRINT_IDENTIFY_MESSAGE": message,
        }
        try:
            subprocess.run(
                self.command,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=True,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            logger.error(
                "Identification provider for %s failed: %s; stdout: %s; stderr: %s",
                printer,
                error,
                str(error.stdout)[:4096],
                str(error.stderr)[:4096],
            )
            raise
