"""Find and stop what a remote process left running on its host after the ssh link died.

When the network to the Robot PC drops, the ssh in the tmux window dies and the hub shows the
process as failed, but inside the container the launch keeps running (field 2026-11-17).
Nothing on the hub side can reach it any more, and starting it again would run two copies.

Every remote command exports ``CONTROL_HUB_ID=<process id>`` first (see command.py). Each
child inherits it, so the whole tree can be found later by reading ``/proc/*/environ``. A
command line would not do: bash replaces itself with the last command of ``a && b``, so the
script text is gone from the process list.
"""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from control_hub.config import LOCAL, HubConfig, Host

TAG = "CONTROL_HUB_ID"
SSH_OPTIONS = (
    "-o", "BatchMode=yes", "-o", "ConnectTimeout=3",
    "-o", "ControlMaster=no", "-o", "ControlPath=none",
)
SIGNALS = ("INT", "TERM", "KILL")

# Runs on the far side (python3 is in the container). Reads {"ids": [...], "signal": ...} on
# stdin, signals every tagged process when asked, and prints what is still tagged.
PROBE = r"""
import json, os, signal, sys
ask = json.load(sys.stdin)
ids = set(ask["ids"])
sig = getattr(signal, "SIG" + ask["signal"]) if ask.get("signal") else None
found = {}
for name in os.listdir("/proc"):
    if not name.isdigit() or int(name) == os.getpid():
        continue
    try:
        with open(f"/proc/{name}/environ", "rb") as f:
            env = f.read().split(b"\0")
        with open(f"/proc/{name}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        continue
    for item in env:
        if item.startswith(b"CONTROL_HUB_ID="):
            pid_id = item.split(b"=", 1)[1].decode(errors="replace")
            if pid_id in ids and cmd:
                found.setdefault(pid_id, []).append([int(name), cmd[:200]])
            break
if sig is not None and ask.get("target") in found:
    for pid, _ in found[ask["target"]]:
        try:
            os.kill(pid, sig)
        except OSError:
            pass
print(json.dumps(found))
"""


def tag_line(pid: str) -> str:
    return f"export {TAG}={shlex.quote(pid)}"


def probe_command(host: Host) -> list[str]:
    """argv that runs PROBE on the host (inside its container if it has one)."""
    inner = f"python3 -c {shlex.quote(PROBE)}"
    if host.container:
        inner = f"docker exec -i {shlex.quote(host.container)} {inner}"
    return ["ssh", *SSH_OPTIONS, *host.ssh_options, host.ssh, inner]


def run_probe(argv: list[str], ids: list[str], signal: str | None = None,
              target: str | None = None, timeout: float = 8.0) -> dict[str, list[list[Any]]]:
    """Tagged processes per id. Raises OSError / subprocess errors / ValueError on failure."""
    ask = json.dumps({"ids": ids, "signal": signal, "target": target})
    done = subprocess.run(argv, input=ask, capture_output=True, text=True, timeout=timeout,
                          check=False)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip().splitlines()
        raise OSError(detail[-1] if detail else f"exit {done.returncode}")
    lines = done.stdout.strip().splitlines()
    if not lines:
        raise ValueError("응답이 비어 있음")
    found = json.loads(lines[-1])
    if not isinstance(found, dict):
        raise ValueError(f"알 수 없는 응답: {lines[-1][:80]}")
    return {k: v for k, v in found.items() if isinstance(v, list)}


@dataclass
class HostReport:
    checked_at: float = 0.0
    error: str | None = None
    # `found` is what the host said at `found_at`. A look that failed keeps both: not being
    # able to ask does not mean that nothing is running there.
    found_at: float = 0.0
    found: dict[str, list[list[Any]]] = field(default_factory=dict)


class RemoteWatcher:
    """Asks each host every few seconds which configured processes are still running there."""

    def __init__(
        self,
        cfg: HubConfig,
        interval_s: float = 30.0,
        runner=run_probe,
        *,
        max_backoff_s: float = 120.0,
        fast_interval_s: float = 3.0,
        fast_window_s: float = 20.0,
        now: Callable[[], float] = time.monotonic,
        should_probe: Callable[[str], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.interval_s = interval_s
        self.max_backoff_s = max_backoff_s
        self._fast_interval_s = fast_interval_s
        self._fast_window_s = fast_window_s
        self._now = now
        self._fast_until = 0.0
        self._should_probe = should_probe
        self._run = runner
        self._reports: dict[str, HostReport] = {}
        self._errors: dict[str, int] = {}
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    @property
    def watching(self) -> bool:
        """The background thread runs, so a host without a report yet will get one soon."""
        return self._thread is not None

    def _ids(self, host: str) -> list[str]:
        return [p.id for p in self.cfg.processes.values() if p.host == host]

    def hosts(self) -> list[str]:
        return [h for h in self.cfg.hosts if h != LOCAL and self._ids(h)]

    def reload(self, cfg: HubConfig) -> None:
        self.cfg = cfg
        with self._lock:
            self._errors.clear()
        if self._started:
            self.start()  # the first remote host may have come with this config
        self._wake.set()

    def refresh(self) -> None:
        """Ask again soon (after a stop, so the screen catches up)."""
        with self._lock:
            self._errors.clear()
            self._fast_until = self._now() + self._fast_window_s
        self._wake.set()

    def next_wait_s(self) -> float:
        with self._lock:
            fails = max(self._errors.values(), default=0)
            fast_until = self._fast_until
        if fails > 0:
            return min(self.interval_s * (2 ** min(fails - 1, 4)), self.max_backoff_s)
        if self._now() < fast_until:
            return min(self.interval_s, self._fast_interval_s)
        return self.interval_s

    def _failed(self, host: str, error: str) -> HostReport:
        with self._lock:
            last = self._reports.get(host) or HostReport()
            report = HostReport(time.time(), error, last.found_at, last.found)
            self._reports[host] = report
        return report

    def check(self, host: str) -> HostReport:
        if self._should_probe is not None and not self._should_probe(host):
            with self._lock:
                self._errors.pop(host, None)
            return self._failed(host, "ping 없음")
        asked_at = time.time()
        try:
            found = self._run(probe_command(self.cfg.hosts[host]), self._ids(host))
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the watching must go on
            with self._lock:
                self._errors[host] = self._errors.get(host, 0) + 1
            return self._failed(host, str(exc) or type(exc).__name__)
        report = HostReport(checked_at=asked_at, found_at=asked_at, found=found)
        with self._lock:
            self._reports[host] = report
            self._errors[host] = 0
        return report

    def signal(self, host: str, pid: str, signal: str) -> int:
        """Send `signal` to every process tagged `pid` on `host`. Returns how many were signalled."""
        if signal not in SIGNALS:
            raise ValueError(signal)
        found = self._run(probe_command(self.cfg.hosts[host]), self._ids(host), signal, pid)
        with self._lock:
            now = time.time()
            self._reports[host] = HostReport(checked_at=now, found_at=now, found=found)
            self._errors.pop(host, None)
            self._fast_until = self._now() + self._fast_window_s
        self._wake.set()
        return len(found.get(pid, []))

    def report(self, host: str) -> HostReport | None:
        with self._lock:
            return self._reports.get(host)

    # ---- thread ----
    def start(self) -> None:
        self._started = True
        if self._thread is None and self.hosts():
            self._thread = threading.Thread(target=self._loop, name="remote-watch", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            for host in self.hosts():
                self.check(host)
            self._wake.wait(self.next_wait_s())
            self._wake.clear()
