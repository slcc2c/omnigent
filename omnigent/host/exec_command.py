"""Deterministic host command execution, CPU/DAW sampling, and macOS display wake handling."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import plistlib
import re
import signal
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

MAX_CAPTURE_BYTES = 256 * 1024
DAYTIME_WAKE_START_HOUR = 8
DAYTIME_WAKE_END_HOUR = 22
DISPLAY_DEFERRED_EXIT_CODE = 75

_DAW_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Logic Pro", re.compile(r"(?i)\blogic pro\b")),
    ("Ableton Live", re.compile(r"(?i)\bableton live\b|/Live\.app/")),
    ("Bitwig Studio", re.compile(r"(?i)\bbitwig\b")),
    ("Pro Tools", re.compile(r"(?i)\bpro tools\b")),
    ("MainStage", re.compile(r"(?i)\bmainstage\b")),
    ("Reaper", re.compile(r"(?i)\breaper\b")),
)


@dataclass(frozen=True)
class HostLoadSample:
    """Real process CPU utilization and active creative audio apps on this host."""

    cpu_count: int
    total_cpu_pct: float
    cpu_ratio: float
    active_daws: tuple[str, ...] = ()
    daw_cpu_pct: float = 0.0


@dataclass(frozen=True)
class ExecCommandResult:
    """Bounded outcome of running a sequence of shell commands on a host."""

    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    display_state: str | None = None
    error: str | None = None


def bound_output(raw: bytes, *, max_bytes: int = MAX_CAPTURE_BYTES) -> str:
    """Decode bytes and cap to *max_bytes* keeping both head and tail context."""
    if len(raw) <= max_bytes:
        return raw.decode("utf-8", errors="replace")
    marker = b"\n... [truncated] ...\n"
    keep = max(0, max_bytes - len(marker))
    head = keep // 2
    tail = keep - head
    combined = raw[:head] + marker + (raw[-tail:] if tail else b"")
    return combined.decode("utf-8", errors="replace")


def sample_host_load(
    *,
    ps_output: str | None = None,
    cpu_count: int | None = None,
) -> HostLoadSample:
    """Compute host CPU ratio from ``ps`` process utilization rather than Mach loadavg."""
    cores = max(1, int(cpu_count if cpu_count is not None else (os.cpu_count() or 1)))
    if ps_output is None:
        try:
            proc = subprocess.run(
                ["ps", "-Ao", "pcpu,comm"],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            ps_output = proc.stdout if proc.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            ps_output = ""
    total_cpu = 0.0
    daw_cpu = 0.0
    daws: set[str] = set()
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        try:
            pct = float(parts[0])
        except ValueError:
            continue
        comm = parts[1]
        total_cpu += max(0.0, pct)
        for label, pat in _DAW_PATTERNS:
            if pat.search(comm):
                daws.add(label)
                daw_cpu += max(0.0, pct)
                break
    ratio = round(min(1.0, total_cpu / (100.0 * cores)), 3)
    return HostLoadSample(
        cpu_count=cores,
        total_cpu_pct=round(total_cpu, 1),
        cpu_ratio=ratio,
        active_daws=tuple(sorted(daws)),
        daw_cpu_pct=round(daw_cpu, 1),
    )


def probe_macos_display_state() -> str:
    """Return ``"awake"``, ``"asleep"``, or ``"locked"`` on macOS (``"awake"`` elsewhere)."""
    if sys.platform != "darwin":
        return "awake"
    try:
        lock_probe = subprocess.run(
            ["/usr/sbin/ioreg", "-a", "-n", "Root", "-d", "1"],
            capture_output=True,
            timeout=5.0,
            check=False,
        )
        if lock_probe.returncode == 0 and lock_probe.stdout:
            root = plistlib.loads(lock_probe.stdout)
            if any(
                bool(user.get("kCGSSessionOnConsoleKey"))
                and bool(user.get("CGSSessionScreenIsLocked"))
                for user in root.get("IOConsoleUsers", ())
                if isinstance(user, Mapping)
            ):
                return "locked"
    except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
        pass
    try:
        wrangler = subprocess.run(
            ["ioreg", "-r", "-n", "IODisplayWrangler"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        match = re.search(r'"CurrentPowerState"\s*=\s*(\d+)', wrangler.stdout or "")
        if match and int(match.group(1)) < 4:
            return "asleep"
    except (OSError, subprocess.SubprocessError):
        pass
    return "awake"


def check_and_prepare_display(
    display_policy: str,
    *,
    now_local: dt.datetime | None = None,
    probe_fn: Callable[[], str] = probe_macos_display_state,
    load_fn: Callable[[], HostLoadSample] = sample_host_load,
    wake_fn: Callable[[], None] | None = None,
) -> tuple[bool, str]:
    """Check display readiness, applying daytime wake when allowed.

    :returns: ``(ready, display_state)``.
    """
    if display_policy == "none":
        return True, "awake"
    state = probe_fn()
    if state == "awake":
        return True, "awake"
    if state == "locked":
        return False, "locked"
    now = now_local or dt.datetime.now()
    in_daytime = DAYTIME_WAKE_START_HOUR <= now.hour < DAYTIME_WAKE_END_HOUR
    if display_policy == "daytime_wake" and in_daytime:
        load = load_fn()
        if not load.active_daws:
            if wake_fn is not None:
                wake_fn()
            else:
                with contextlib.suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(
                        ["caffeinate", "-u", "-t", "30"],
                        capture_output=True,
                        timeout=5.0,
                        check=False,
                    )
                    time.sleep(2.0)
            after = probe_fn()
            return after == "awake", after
    return False, state


def probe_local_codex_quota(codex_home: Path | None = None) -> dict[str, Any] | None:
    """Read the newest local Codex CLI rollout 7-day rate-limit snapshot if present."""
    root = (codex_home or (Path.home() / ".codex")) / "sessions"
    if not root.is_dir():
        return None
    candidates = sorted(
        root.rglob("*.jsonl"),
        key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        reverse=True,
    )[:8]
    for path in candidates:
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for line in reversed(lines[-200:]):
            if "rate_limits" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload") if isinstance(obj, dict) else None
            limits = (
                payload.get("rate_limits")
                if isinstance(payload, dict)
                else obj.get("rate_limits")
                if isinstance(obj, dict)
                else None
            )
            if isinstance(limits, dict) and limits:
                return {"source": "codex-rollout", "rate_limits": limits}
    return None


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    pid = proc.pid
    if pid is None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGTERM)
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(pid, signal.SIGKILL)


class HostCommandExecutor:
    """Tracks in-flight ``host.exec_command`` jobs and optional wake notifications."""

    def __init__(self) -> None:
        self._active: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()
        self._deferred_count = 0
        self._wake_task: asyncio.Task[None] | None = None

    def register_deferred_display(
        self,
        on_wake: Callable[[], Awaitable[None]],
        *,
        poll_interval_s: float = 10.0,
        probe_fn: Callable[[], str] = probe_macos_display_state,
    ) -> None:
        """Start a bounded wake watcher only while at least one check is deferred."""
        self._deferred_count += 1
        if self._wake_task is not None and not self._wake_task.done():
            return

        async def _watch() -> None:
            try:
                while self._deferred_count > 0:
                    await asyncio.sleep(poll_interval_s)
                    state = await asyncio.to_thread(probe_fn)
                    if state == "awake":
                        self._deferred_count = 0
                        await on_wake()
                        return
            except asyncio.CancelledError:
                return

        self._wake_task = asyncio.create_task(_watch())

    def stop_watchers(self) -> None:
        """Cancel any active display wake watcher and running command trees."""
        self._deferred_count = 0
        if self._wake_task is not None and not self._wake_task.done():
            self._wake_task.cancel()
        for proc in list(self._active.values()):
            _kill_process_group(proc)
        self._active.clear()

    def cancel(self, request_id: str) -> bool:
        """Terminate an in-flight command request by ID."""
        self._cancelled.add(request_id)
        proc = self._active.get(request_id)
        if proc is None:
            return False
        _kill_process_group(proc)
        return True

    async def execute(
        self,
        *,
        request_id: str,
        cwd: str,
        commands: Sequence[str],
        env: Mapping[str, str] | None = None,
        timeout_s: int = 600,
        display_policy: str = "none",
        on_wake: Callable[[], Awaitable[None]] | None = None,
    ) -> ExecCommandResult:
        """Run *commands* sequentially in *cwd* with process-group cleanup and bounded output."""
        started = time.monotonic()
        if not commands:
            return ExecCommandResult(
                status="failed",
                exit_code=1,
                stdout="",
                stderr="",
                duration_ms=0,
                error="commands must not be empty",
            )
        work_dir = Path(cwd).expanduser()
        if not work_dir.is_dir():
            return ExecCommandResult(
                status="failed",
                exit_code=1,
                stdout="",
                stderr="",
                duration_ms=0,
                error=f"working directory does not exist: {work_dir}",
            )
        if display_policy != "none":
            ready, display_state = await asyncio.to_thread(
                check_and_prepare_display, display_policy
            )
            if not ready:
                if on_wake is not None:
                    self.register_deferred_display(on_wake)
                return ExecCommandResult(
                    status="deferred_display",
                    exit_code=DISPLAY_DEFERRED_EXIT_CODE,
                    stdout="",
                    stderr="",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    display_state=display_state,
                    error=f"display is {display_state}; deferred until wake",
                )

        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        deadline = started + max(1, timeout_s)
        last_code = 0

        try:
            for command in commands:
                if request_id in self._cancelled:
                    return ExecCommandResult(
                        status="cancelled",
                        exit_code=None,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error="command cancelled",
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return ExecCommandResult(
                        status="timeout",
                        exit_code=None,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error=f"command timed out after {timeout_s}s",
                    )
                proc = await asyncio.create_subprocess_exec(
                    "/bin/bash",
                    "-lc",
                    command,
                    cwd=str(work_dir),
                    env=merged_env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                )
                self._active[request_id] = proc
                try:
                    out, err = await asyncio.wait_for(proc.communicate(), timeout=remaining)
                except TimeoutError:
                    _kill_process_group(proc)
                    with contextlib.suppress(Exception):
                        await proc.wait()
                    return ExecCommandResult(
                        status="timeout",
                        exit_code=None,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error=f"command timed out after {timeout_s}s",
                    )
                finally:
                    self._active.pop(request_id, None)

                stdout_chunks.append(out or b"")
                stderr_chunks.append(err or b"")
                last_code = int(proc.returncode or 0)
                if request_id in self._cancelled:
                    return ExecCommandResult(
                        status="cancelled",
                        exit_code=last_code,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error="command cancelled",
                    )
                if last_code == DISPLAY_DEFERRED_EXIT_CODE and display_policy != "none":
                    if on_wake is not None:
                        self.register_deferred_display(on_wake)
                    return ExecCommandResult(
                        status="deferred_display",
                        exit_code=last_code,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        display_state="asleep",
                        error="command requested display-wake deferral",
                    )
                if last_code != 0:
                    return ExecCommandResult(
                        status="failed",
                        exit_code=last_code,
                        stdout=bound_output(b"".join(stdout_chunks)),
                        stderr=bound_output(b"".join(stderr_chunks)),
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error=f"command exited with status {last_code}",
                    )
            return ExecCommandResult(
                status="ok",
                exit_code=last_code,
                stdout=bound_output(b"".join(stdout_chunks)),
                stderr=bound_output(b"".join(stderr_chunks)),
                duration_ms=int((time.monotonic() - started) * 1000),
                display_state="awake" if display_policy != "none" else None,
            )
        finally:
            self._cancelled.discard(request_id)
