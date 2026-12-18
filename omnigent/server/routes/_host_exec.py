"""Server-side proxy for deterministic ``host.exec_command`` tunnel frames."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from omnigent.host.frames import (
    CAP_HOST_EXEC_COMMAND,
    HostExecCancelFrame,
    HostExecCommandFrame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostConnection, HostRegistry


class HostExecError(RuntimeError):
    """Raised when a host cannot execute a deterministic command request."""


@dataclass(frozen=True)
class HostExecOutcome:
    """Normalized server-side result of ``exec_command_on_host``."""

    status: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    display_state: str | None = None
    error: str | None = None


async def exec_command_on_host(
    host_registry: HostRegistry,
    host_id: str,
    *,
    cwd: str,
    commands: Sequence[str],
    env: Mapping[str, str] | None = None,
    timeout_s: int = 600,
    display_policy: str = "none",
    user_id: str | None = None,
) -> HostExecOutcome:
    """Send ``host.exec_command`` over *host_id*'s tunnel and await its bounded result."""
    conn: HostConnection | None = host_registry.get(host_id)
    if conn is None:
        target = host_id.strip().lower()
        for online_id in host_registry.online_host_ids():
            candidate = host_registry.get(online_id)
            if candidate is not None and candidate.hello.name.strip().lower() == target:
                conn = candidate
                break
    if conn is None:
        raise HostExecError(f"host {host_id!r} is offline")
    if CAP_HOST_EXEC_COMMAND not in conn.hello.capabilities:
        raise HostExecError(f"host {host_id!r} does not advertise {CAP_HOST_EXEC_COMMAND}")

    request_id = f"exec_{secrets.token_hex(12)}"
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    conn.pending_exec_commands[request_id] = future
    frame = HostExecCommandFrame(
        request_id=request_id,
        cwd=cwd,
        commands=list(commands),
        env=dict(env or {}),
        timeout_s=timeout_s,
        display_policy=display_policy,
    )
    try:
        conn.enqueue(encode_host_frame(frame))
        raw = await asyncio.wait_for(future, timeout=float(timeout_s) + 30.0)
    except TimeoutError as exc:
        conn.enqueue(encode_host_frame(HostExecCancelFrame(request_id=request_id)))
        raise HostExecError(f"host command timed out after {timeout_s}s") from exc
    finally:
        conn.pending_exec_commands.pop(request_id, None)

    return HostExecOutcome(
        status=str(raw.get("status") or "failed"),
        exit_code=raw.get("exit_code"),
        stdout=str(raw.get("stdout") or ""),
        stderr=str(raw.get("stderr") or ""),
        duration_ms=int(raw.get("duration_ms") or 0),
        display_state=raw.get("display_state"),
        error=raw.get("error"),
    )
