"""systemd service notifications: readiness, watchdog keep-alive and shutdown.

Only active when the process was started by systemd with ``Type=notify`` (it sets
``NOTIFY_SOCKET``); otherwise every call is a no-op, so the same code runs under tmux,
Docker or a plain terminal. With ``WatchdogSec=`` in the unit, systemd restarts the bot
if the trading loop stops pinging — e.g. a network call that hangs forever — instead of
leaving open positions unmanaged behind a process that is alive but stuck.
"""

from __future__ import annotations

import logging
import os
import socket
import time
from collections.abc import Callable, Mapping

log = logging.getLogger(__name__)


class SystemdNotifier:
    def __init__(self, env: Mapping[str, str] | None = None, clock: Callable[[], float] = time.monotonic):
        env = os.environ if env is None else env
        address = env.get("NOTIFY_SOCKET") or None
        # "@name" is an abstract-namespace socket: the kernel name starts with a NUL byte
        self._address = "\0" + address[1:] if address and address.startswith("@") else address
        self.watchdog_seconds: float | None = None
        usec, pid = env.get("WATCHDOG_USEC"), env.get("WATCHDOG_PID")
        if self._address and usec and (not pid or pid == str(os.getpid())):
            try:
                self.watchdog_seconds = int(usec) / 1_000_000 or None
            except ValueError:
                log.warning("ignoring invalid WATCHDOG_USEC=%r", usec)
        self._clock = clock
        self._last_ping: float | None = None
        self._failed = False

    @property
    def enabled(self) -> bool:
        return self._address is not None

    def notify(self, message: str) -> bool:
        if not self._address:
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
                sock.connect(self._address)
                sock.sendall(message.encode())
        except OSError as exc:
            if not self._failed:  # log once: a broken socket must not flood the journal
                log.warning("systemd notify failed: %s", exc)
                self._failed = True
            return False
        self._failed = False
        return True

    def ready(self, status: str = "") -> None:
        self.notify("READY=1" + (f"\nSTATUS={status}" if status else ""))

    def ping(self) -> None:
        """Watchdog keep-alive, rate-limited to three times per watchdog interval."""
        if not self.watchdog_seconds:
            return
        now = self._clock()
        due = self._last_ping is None or now - self._last_ping >= self.watchdog_seconds / 3
        if due and self.notify("WATCHDOG=1"):
            self._last_ping = now

    def stopping(self) -> None:
        self.notify("STOPPING=1")
