"""24/7 operation: systemd notify/watchdog, alert delivery at shutdown, DB lock lifecycle."""

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

import run
from bot import lock as lockmod
from bot.config import AppConfig
from bot.lock import Lock, LockError
from bot.notify import Notifier, NullNotifier
from bot.runner import Runner
from bot.store import Store
from bot.watchdog import SystemdNotifier
from tests.test_bot import synthetic
from tests.test_runner import FakeExchange

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def notify_socket():
    """A bound abstract-namespace datagram socket, like the one systemd provides."""
    name = f"binance-bot-test-{secrets.token_hex(4)}"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind("\0" + name)
    sock.settimeout(1.0)
    yield "@" + name, sock
    sock.close()


def received(sock) -> list[str]:
    out = []
    sock.settimeout(0.2)
    try:
        while True:
            out.append(sock.recv(4096).decode())
    except TimeoutError:
        return out


# ---- SystemdNotifier ------------------------------------------------------------


def test_notifier_is_a_no_op_outside_systemd():
    sd = SystemdNotifier(env={})
    assert not sd.enabled and sd.watchdog_seconds is None
    assert sd.notify("READY=1") is False
    sd.ready("x")
    sd.ping()
    sd.stopping()


def test_notifier_sends_lifecycle_messages(notify_socket):
    address, sock = notify_socket
    sd = SystemdNotifier(env={"NOTIFY_SOCKET": address})
    sd.ready("paper BTC/USDT 15m")
    sd.stopping()
    assert received(sock) == ["READY=1\nSTATUS=paper BTC/USDT 15m", "STOPPING=1"]


def test_notifier_uses_filesystem_sockets_too():
    folder = tempfile.mkdtemp(prefix="bb", dir="/tmp")  # short path: AF_UNIX paths are ~108 bytes max
    try:
        path = os.path.join(folder, "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.bind(path)
            assert SystemdNotifier(env={"NOTIFY_SOCKET": path}).notify("READY=1")
            assert received(sock) == ["READY=1"]
    finally:
        shutil.rmtree(folder)


def test_watchdog_pings_are_rate_limited(notify_socket):
    address, sock = notify_socket
    now = [100.0]
    sd = SystemdNotifier(env={"NOTIFY_SOCKET": address, "WATCHDOG_USEC": "30000000"}, clock=lambda: now[0])
    assert sd.watchdog_seconds == 30
    sd.ping()
    sd.ping()  # same instant: suppressed
    now[0] += 9.9
    sd.ping()  # < interval / 3: suppressed
    now[0] += 0.2
    sd.ping()
    assert received(sock) == ["WATCHDOG=1", "WATCHDOG=1"]


def test_watchdog_meant_for_another_process_is_ignored(notify_socket):
    address, _ = notify_socket
    sd = SystemdNotifier(env={"NOTIFY_SOCKET": address, "WATCHDOG_USEC": "30000000", "WATCHDOG_PID": "1"})
    assert sd.enabled and sd.watchdog_seconds is None


def test_unreachable_socket_never_raises(caplog):
    sd = SystemdNotifier(env={"NOTIFY_SOCKET": "@binance-bot-nobody-listens", "WATCHDOG_USEC": "1000000"})
    assert sd.notify("READY=1") is False
    sd.ping()
    assert sum("systemd notify failed" in r.message for r in caplog.records) == 1, "logged once, not per ping"


# ---- Runner lifecycle -------------------------------------------------------------


class RecordingSystemd:
    def __init__(self):
        self.events: list[str] = []

    def ready(self, status: str = "") -> None:
        self.events.append("ready")

    def ping(self) -> None:
        self.events.append("ping")

    def stopping(self) -> None:
        self.events.append("stopping")


class FlushRecordingNotifier(NullNotifier):
    def __init__(self):
        super().__init__()
        self.events: list[str] = []

    def send(self, text: str) -> None:
        self.events.append(text)

    def flush(self, timeout: float = 10.0) -> bool:
        self.events.append("<flush>")
        return True


def one_tick(runner: Runner) -> None:
    original = runner.tick

    def tick_then_stop(backoff: float) -> float:
        delay = original(backoff)
        runner._stop = True
        return delay

    runner.tick = tick_then_stop  # type: ignore[method-assign]


def test_runner_reports_its_lifecycle_to_systemd_and_flushes_alerts():
    sd, notifier = RecordingSystemd(), FlushRecordingNotifier()
    r = Runner(
        AppConfig(), "paper", exchange=FakeExchange(synthetic(600)), store=Store(), notifier=notifier, systemd=sd
    )
    one_tick(r)
    assert r.run() == 0
    assert sd.events[0] == "ready" and "ping" in sd.events and sd.events[-1] == "stopping"
    assert notifier.events[-2].endswith("bot stopped") and notifier.events[-1] == "<flush>"


def test_runner_releases_the_db_lock_it_took(tmp_path):
    # Regression: the Store's lock file outlived every run, so a recreated Docker
    # container (new hostname) could never take it again.
    cfg = AppConfig(db_path=str(tmp_path / "bot.db"))
    r = Runner(cfg, "paper", exchange=FakeExchange(synthetic(600)), notifier=NullNotifier(), systemd=RecordingSystemd())
    lock_file = Path(str(tmp_path / "bot.paper.db") + ".lock")
    assert lock_file.exists()
    one_tick(r)
    r.run()
    assert not lock_file.exists()
    Store(tmp_path / "bot.paper.db").close()  # a new instance starts cleanly


def test_runner_leaves_an_injected_store_open():
    store = Store()
    r = Runner(AppConfig(), "paper", exchange=FakeExchange(synthetic(600)), store=store, notifier=NullNotifier())
    r.systemd = RecordingSystemd()
    one_tick(r)
    r.run()
    assert store.get("last_bar") is not None  # still usable by its owner


def test_cli_refuses_when_another_instance_holds_the_db(tmp_path, capsys, monkeypatch, live_pid):
    monkeypatch.setattr(run, "load_dotenv", lambda *args, **kwargs: False)  # never read a developer's .env
    cfg = tmp_path / "config.yaml"
    body = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    cfg.write_text(body.replace("db_path: data/bot.db", f"db_path: {tmp_path / 'bot.db'}"), encoding="utf-8")
    # another live process of this boot holds the paper DB (a lock by this very process would
    # look like a leftover from an earlier process with the same pid, which is taken over)
    write_lock(Path(str(tmp_path / "bot.paper.db") + ".lock"), live_pid, lockmod._hostname(), lockmod._boot_id())
    monkeypatch.setattr(Runner, "run", lambda self: pytest.fail("the bot started despite the lock"))
    assert run.main(["-c", str(cfg), "paper"]) == 2
    assert "database in use by another bot instance" in capsys.readouterr().err


# ---- notifier delivery at shutdown -------------------------------------------------------


def test_flush_waits_for_messages_still_being_sent(monkeypatch):
    # Regression: sends run on daemon threads, so "bot stopped" was usually lost on exit.
    delivered: list[str] = []
    n = Notifier(token="t", chat_id="c")

    def slow_send(text: str) -> None:
        time.sleep(0.2)
        delivered.append(text)

    monkeypatch.setattr(n, "_send_async", slow_send)
    n.send("bot stopped")
    assert n.flush(timeout=5) is True
    assert delivered == ["bot stopped"]


def test_flush_is_bounded(monkeypatch):
    n = Notifier(token="t", chat_id="c")
    release = threading.Event()
    monkeypatch.setattr(n, "_send_async", lambda text: release.wait(5))
    n.send("stuck")
    started = time.monotonic()
    assert n.flush(timeout=0.2) is False
    assert time.monotonic() - started < 2
    release.set()


# ---- DB lock across reboots --------------------------------------------------------------


@pytest.fixture
def live_pid():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])  # noqa: S603
    yield proc.pid
    proc.kill()
    proc.wait()


def write_lock(path: Path, pid: int, host: str, boot: str | None) -> None:
    holder = {"pid": pid, "host": host, "token": secrets.token_hex(12)}
    if boot is not None:
        holder["boot"] = boot
    path.write_text(json.dumps(holder), encoding="utf-8")


@pytest.mark.skipif(lockmod._boot_id() is None, reason="needs /proc/sys/kernel/random/boot_id (Linux)")
def test_lock_from_an_earlier_boot_is_stale_even_if_its_pid_is_reused(tmp_path, live_pid):
    path = tmp_path / "bot.db.lock"
    write_lock(path, live_pid, lockmod._hostname(), boot="00000000-old-boot")
    Lock.acquire(path).release()  # taken over despite the live pid


def test_lock_held_by_a_live_process_of_this_boot_is_respected(tmp_path, live_pid):
    path = tmp_path / "bot.db.lock"
    write_lock(path, live_pid, lockmod._hostname(), boot=lockmod._boot_id())
    with pytest.raises(LockError, match=f"pid {live_pid}"):
        Lock.acquire(path)
    write_lock(path, live_pid, lockmod._hostname(), boot=None)  # lock written by an older version
    with pytest.raises(LockError):
        Lock.acquire(path)


def test_lock_from_another_host_is_never_taken(tmp_path):
    path = tmp_path / "bot.db.lock"
    write_lock(path, 999_999, "some-other-machine", boot="whatever")
    with pytest.raises(LockError, match="some-other-machine"):
        Lock.acquire(path)
