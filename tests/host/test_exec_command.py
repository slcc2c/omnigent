"""Unit tests for deterministic host command execution, CPU/DAW sampling, and display wake."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path

import pytest

from omnigent.host.exec_command import (
    DISPLAY_DEFERRED_EXIT_CODE,
    HostCommandExecutor,
    HostLoadSample,
    bound_output,
    check_and_prepare_display,
    probe_local_codex_quota,
    sample_host_load,
)
from omnigent.host.frames import (
    CAP_HOST_EXEC_COMMAND,
    HOST_CAPABILITIES,
    HostDisplayWakeFrame,
    HostExecCancelFrame,
    HostExecCommandFrame,
    HostExecCommandResultFrame,
    decode_host_frame,
    encode_host_frame,
)


def test_host_exec_frames_round_trip() -> None:
    assert CAP_HOST_EXEC_COMMAND in HOST_CAPABILITIES
    req = HostExecCommandFrame(
        request_id="exec_1",
        cwd="/tmp",
        commands=["echo ok"],
        env={"FOO": "bar"},
        timeout_s=30,
        display_policy="daytime_wake",
    )
    assert decode_host_frame(encode_host_frame(req)) == req
    res = HostExecCommandResultFrame(
        request_id="exec_1",
        status="ok",
        exit_code=0,
        stdout="ok\n",
        stderr="",
        duration_ms=12,
        display_state="awake",
    )
    assert decode_host_frame(encode_host_frame(res)) == res
    cancel = HostExecCancelFrame(request_id="exec_1")
    assert decode_host_frame(encode_host_frame(cancel)) == cancel
    wake = HostDisplayWakeFrame(display_state="awake")
    assert decode_host_frame(encode_host_frame(wake)) == wake


def test_bound_output_truncates_with_head_and_tail() -> None:
    raw = (b"A" * 500) + (b"B" * 500)
    out = bound_output(raw, max_bytes=120)
    assert "... [truncated] ..." in out
    assert out.startswith("A")
    assert out.endswith("B")


def test_sample_host_load_uses_ps_cpu_and_detects_daws() -> None:
    ps_text = (
        "  %CPU COMMAND\n"
        " 140.0 /Applications/Logic Pro.app/Contents/MacOS/Logic Pro\n"
        "  20.0 python3\n"
    )
    sample = sample_host_load(ps_output=ps_text, cpu_count=8)
    assert sample.cpu_count == 8
    assert sample.total_cpu_pct == 160.0
    assert sample.cpu_ratio == 0.2
    assert sample.active_daws == ("Logic Pro",)
    assert sample.daw_cpu_pct == 140.0


def test_check_and_prepare_display_daytime_wake_vs_overnight_vs_locked() -> None:
    woke = {"count": 0}
    state = {"current": "asleep"}

    def fake_wake() -> None:
        woke["count"] += 1
        state["current"] = "awake"

    ready, after = check_and_prepare_display(
        "daytime_wake",
        now_local=dt.datetime(2026, 12, 13, 14, 0),
        probe_fn=lambda: state["current"],
        load_fn=lambda: HostLoadSample(cpu_count=8, total_cpu_pct=5.0, cpu_ratio=0.01),
        wake_fn=fake_wake,
    )
    assert ready is True and after == "awake" and woke["count"] == 1

    # Overnight stays quiet and defers without waking the monitor.
    woke["count"] = 0
    state["current"] = "asleep"
    ready_night, after_night = check_and_prepare_display(
        "daytime_wake",
        now_local=dt.datetime(2026, 12, 13, 2, 30),
        probe_fn=lambda: state["current"],
        load_fn=lambda: HostLoadSample(cpu_count=8, total_cpu_pct=5.0, cpu_ratio=0.01),
        wake_fn=fake_wake,
    )
    assert ready_night is False and after_night == "asleep" and woke["count"] == 0

    # Locked screen always defers even during daytime.
    ready_locked, after_locked = check_and_prepare_display(
        "daytime_wake",
        now_local=dt.datetime(2026, 12, 13, 14, 0),
        probe_fn=lambda: "locked",
        load_fn=lambda: HostLoadSample(cpu_count=8, total_cpu_pct=5.0, cpu_ratio=0.01),
        wake_fn=fake_wake,
    )
    assert ready_locked is False and after_locked == "locked"


@pytest.mark.asyncio
async def test_host_command_executor_runs_timeouts_and_defers(tmp_path: Path) -> None:
    executor = HostCommandExecutor()
    ok = await executor.execute(
        request_id="r1",
        cwd=str(tmp_path),
        commands=["echo hello", "printf world"],
        timeout_s=10,
    )
    assert ok.status == "ok" and ok.exit_code == 0
    assert "hello" in ok.stdout and "world" in ok.stdout

    timed = await executor.execute(
        request_id="r2",
        cwd=str(tmp_path),
        commands=["sleep 5"],
        timeout_s=1,
    )
    assert timed.status == "timeout"

    woken = asyncio.Event()

    async def on_wake() -> None:
        woken.set()

    deferred = await executor.execute(
        request_id="r3",
        cwd=str(tmp_path),
        commands=[f"exit {DISPLAY_DEFERRED_EXIT_CODE}"],
        display_policy="defer_if_asleep",
        on_wake=on_wake,
    )
    assert deferred.status == "deferred_display"
    assert deferred.exit_code == DISPLAY_DEFERRED_EXIT_CODE
    executor.stop_watchers()


def test_probe_local_codex_quota_reads_latest_rollout(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions" / "2026"
    sessions.mkdir(parents=True)
    rollout = sessions / "rollout.jsonl"
    rollout.write_text(
        '{"payload":{"rate_limits":{"secondary":{"used_percent":42.0}}}}\n',
        encoding="utf-8",
    )
    snap = probe_local_codex_quota(tmp_path)
    assert snap is not None
    assert snap["source"] == "codex-rollout"
    assert snap["rate_limits"]["secondary"]["used_percent"] == 42.0


def test_probe_macos_display_state_detects_ioreg_screen_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plistlib
    import subprocess
    import sys

    from omnigent.host import exec_command as ec

    monkeypatch.setattr(sys, "platform", "darwin")

    locked_plist = plistlib.dumps(
        {
            "IOConsoleUsers": [
                {"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": True}
            ]
        }
    )

    def fake_run_locked(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert cmd[:2] == ["/usr/sbin/ioreg", "-a"]
        return subprocess.CompletedProcess(cmd, 0, stdout=locked_plist, stderr=b"")

    monkeypatch.setattr(ec.subprocess, "run", fake_run_locked)
    assert ec.probe_macos_display_state() == "locked"

    unlocked_plist = plistlib.dumps(
        {
            "IOConsoleUsers": [
                {"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": False}
            ]
        }
    )

    def fake_run_awake(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[object]:
        if cmd[0] == "/usr/sbin/ioreg":
            return subprocess.CompletedProcess(cmd, 0, stdout=unlocked_plist, stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout='"CurrentPowerState" = 4\n', stderr="")

    monkeypatch.setattr(ec.subprocess, "run", fake_run_awake)
    assert ec.probe_macos_display_state() == "awake"
