"""Server-side deterministic workflow DAG runner backed by ``session_journal``."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import shlex
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnigent.entities.workflow import Workflow
from omnigent.entities.workflow_questions import (
    answers_from_content,
    normalize_questions,
    question_form,
    status_text,
    workflow_elicitation_id,
)
from omnigent.runtime import session_stream
from omnigent.runtime.session_stream import SubscriberOverflowError
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._host_exec import HostExecError, HostExecOutcome, exec_command_on_host
from omnigent.server.schemas import (
    ElicitationRequestEvent,
    ElicitationRequestParams,
    SessionEventInput,
)
from omnigent.stores import ConversationStore
from omnigent.stores.session_journal_store import SessionJournalStore

_logger = logging.getLogger(__name__)

_PROTECTED_SNAPSHOT_SENTINEL = "#PROTECTED_SNAPSHOT_V1"
_PROTECTED_SNAPSHOT_SCRIPT = (
    "import hashlib, pathlib, subprocess; "
    "print('#PROTECTED_SNAPSHOT_V1'); "
    "p = subprocess.run(['git', 'status', '--porcelain'], capture_output=True, text=True); "
    "raise SystemExit(p.returncode) if p.returncode != 0 else None; "
    "[print(f'{ln[:2]}\\t'"
    "f\"{hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() "
    "if pathlib.Path(path).is_file() else 'MISSING'}\\t{path}\") "
    "for ln in p.stdout.splitlines() if ln.strip() "
    "for raw in [ln[3:].strip() if len(ln) > 3 and ln[2] == ' ' else ln.strip()] "
    "for path in [(raw.split(' -> ', 1)[1] if ' -> ' in raw else raw).strip('\"')] "
    "if path]"
)
_PROTECTED_SNAPSHOT_CMD = f"python3 -c {shlex.quote(_PROTECTED_SNAPSHOT_SCRIPT)}"


# Codex Pro 7-day cap active until Dec 27, 2026 10:32 PM CST (2026-12-28T04:32:00Z = 1798432320).
_CODEX_7D_COOLDOWN_UNTIL_EPOCH = 1798432320.0


def _codex_in_7d_cooldown() -> bool:
    return (
        not os.environ.get("PYTEST_CURRENT_TEST")
        and time.time() < _CODEX_7D_COOLDOWN_UNTIL_EPOCH
    )


def _parse_protected_snapshot(stdout: str) -> dict[str, str] | None:
    """Parse sentinel-prefixed protected-path snapshot output into ``{path: status:hash}``."""
    lines = stdout.splitlines()
    if not lines or lines[0].strip() != _PROTECTED_SNAPSHOT_SENTINEL:
        return None
    snapshot: dict[str, str] = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        status_code, digest, path = parts
        if path:
            snapshot[path] = f"{status_code}:{digest}"
    return snapshot

# Default tri-vendor role-profile ladders (Codex Pro, Claude Max, and interactive-reserved
# Antigravity, with economy fallbacks; subscription runs gate on real quota %, not API-eq USD).
ROLE_PROFILE_DEFAULTS: dict[str, tuple[dict[str, str], ...]] = {
    "explore_cheap": (
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "low"},
        {"harness": "antigravity-native", "model": "gemini-4-hydrogen-medium", "effort": "medium"},
        {"harness": "claude-native", "model": "sonnet", "effort": "medium"},
        {"harness": "pi-native", "model": "default", "effort": "low"},
    ),
    "implement_light": (
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "medium"},
        {"harness": "antigravity-native", "model": "gemini-4-hydrogen-medium", "effort": "medium"},
        {"harness": "claude-native", "model": "sonnet", "effort": "medium"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "implement_deep": (
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-carbon-high", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "implement_swiftui": (
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-carbon-high", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "architect_plan": (
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "cross_review_adversarial": (
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-carbon-high", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "ui_visual": (
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
    "boost_deep": (
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "xhigh"},
        {"harness": "claude-native", "model": "fable", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-carbon-high", "effort": "high"},
        {"harness": "antigravity-native", "model": "gemini-4-neon-high", "effort": "high"},
        {"harness": "pi-native", "model": "default", "effort": "medium"},
    ),
}

_DECLINE_ACTIONS = frozenset({"decline", "cancel"})
_DECLINE_LABELS = frozenset({"reject", "cancel", "decline", "abort", "stop", "no"})
_VERDICT_REJECT_RE = re.compile(r"(?im)^\s*(?:\*\*)?verdict\s*:\s*reject\b")
_MAX_FEEDBACK_STDOUT_CHARS = 1500
_MAX_FEEDBACK_STDERR_CHARS = 2000
_DEFAULT_AGENT_STEP_TIMEOUT_S = 900
_BOOT_WATCHDOG_S = 30.0
# Non-repairable host environment or OS permission block (e.g. missing TCC grant
# or open user application). Distinct from EX_TEMPFAIL (75) display deferral.
EX_NOPERM = 77

_ACTIVE_RUNNERS: set[WorkflowRunner] = set()


def resolve_active_workflow_gate(
    session_id: str,
    elicitation_id: str,
    *,
    action: str,
    content: Mapping[str, Any] | None = None,
) -> bool:
    """Deliver a verdict to any active ``WorkflowRunner`` gate owned by *session_id*."""
    for runner in list(_ACTIVE_RUNNERS):
        if runner.resolve_gate(
            elicitation_id,
            action=action,
            content=content,
            expected_session_id=session_id,
        ):
            return True
    return False


def is_deterministic_workflow(workflow: Workflow | Sequence[Mapping[str, Any]]) -> bool:
    """Return True when any step declares deterministic execution or ``on_fail`` routing."""
    steps = workflow.steps if isinstance(workflow, Workflow) else workflow
    return any(
        step.get("kind", "agent") != "agent"
        or step.get("on_fail") is not None
        or step.get("check") is not None
        or step.get("gate") is not None
        or step.get("subworkflow") is not None
        or step.get("agent") is not None
        for step in steps
    )


def resolve_role_candidate(
    agent_cfg: Mapping[str, Any] | None,
    *,
    attempt: int = 1,
    max_attempts: int = 1,
    quota_pct_by_harness: Mapping[str, float] | None = None,
    is_background: bool = False,
) -> dict[str, str]:
    """Resolve ``{harness, model, effort}`` honoring 85% BG / 95% explicit quota ceilings."""
    cfg = dict(agent_cfg or {})
    if cfg.get("harness") and cfg.get("model"):
        effort = str(cfg.get("effort") or "medium")
        if attempt > 1 and attempt >= max_attempts and effort == "medium":
            effort = "high"
        return {
            "harness": str(cfg["harness"]),
            "model": str(cfg["model"]),
            "effort": effort,
        }
    profile = str(cfg.get("role_profile") or "implement_deep")
    ladder = ROLE_PROFILE_DEFAULTS.get(profile, ROLE_PROFILE_DEFAULTS["implement_deep"])
    codex_cooldown = _codex_in_7d_cooldown()
    ceiling = 85.0 if is_background else 95.0
    quotas = dict(quota_pct_by_harness or {})
    if codex_cooldown:
        quotas.setdefault("codex-native", 100.0)
    agy_bg_ceiling = 85.0 if codex_cooldown else 60.0
    for candidate in ladder:
        cand_ceiling = (
            agy_bg_ceiling
            if (is_background and candidate["harness"] == "antigravity-native")
            else ceiling
        )
        used = quotas.get(candidate["harness"])
        if used is not None and used >= cand_ceiling:
            continue
        selected = dict(candidate)
        if attempt > 1 and attempt >= max_attempts and selected["effort"] in ("low", "medium"):
            selected["effort"] = "high"
        return selected
    return dict(ladder[-1])


def _evaluate_auto_pass(expr: str, context: Mapping[str, Any]) -> bool:
    """Evaluate simple ``key == value`` / ``a == 0 and b == 0`` gate predicates safely."""
    clauses = [part.strip() for part in expr.split(" and ") if part.strip()]
    if not clauses:
        return False
    for clause in clauses:
        if "==" in clause:
            lhs, rhs = (part.strip() for part in clause.split("==", 1))
            actual = context.get(lhs)
            if str(actual).lower() != rhs.strip("'\"").lower():
                return False
        elif "!=" in clause:
            lhs, rhs = (part.strip() for part in clause.split("!=", 1))
            actual = context.get(lhs)
            if str(actual).lower() == rhs.strip("'\"").lower():
                return False
        else:
            if not bool(context.get(clause)):
                return False
    return True


def _render_template(text: str, inputs: Mapping[str, Any]) -> str:
    rendered = text
    for key, value in inputs.items():
        rendered = rendered.replace(f"${{inputs.{key}}}", str(value))
        rendered = rendered.replace(f"{{{{inputs.{key}}}}}", str(value))
    return rendered


def _resolve_role_profile(agent_cfg: Mapping[str, Any], inputs: Mapping[str, Any]) -> str:
    raw = str(agent_cfg.get("role_profile") or "").strip()
    if not raw:
        return "implement_deep"
    rendered = _render_template(raw, inputs).strip()
    if not rendered or "${" in rendered or "{{" in rendered:
        return "implement_deep"
    return rendered


def _derive_workflow_branch_name(raw_branch: str, session_id: str) -> str:
    from omnigent.host.git_worktree import WorktreeError, validate_branch_name

    fallback = f"wf/{session_id[:12]}"
    candidate = (raw_branch or "").strip()
    if not candidate or "${" in candidate or "{{" in candidate:
        return fallback
    # Collapse characters git forbids in ref names.
    sanitized = re.sub(r"[\x00-\x20~^:?*\[\\\x7f]+", "-", candidate)
    sanitized = sanitized.replace("@{", "-").replace("..", "-")
    sanitized = re.sub(r"/+", "/", sanitized)
    parts: list[str] = []
    for part in sanitized.split("/"):
        cleaned = part.strip(".-")
        if cleaned.endswith(".lock"):
            cleaned = cleaned[: -len(".lock")].rstrip(".-")
        if cleaned:
            parts.append(cleaned)
    if not parts:
        return fallback
    suffix = session_id[:6]
    if not parts[-1].endswith(suffix):
        parts[-1] = f"{parts[-1]}-{suffix}"
    branch_name = "/".join(parts)
    try:
        validate_branch_name(branch_name)
    except WorktreeError:
        return fallback
    return branch_name


@dataclass
class _RunContext:
    session_id: str
    workflow_id: str
    host_id: str | None
    workspace: str
    user_id: str | None
    inputs: dict[str, Any] = field(default_factory=dict)
    trigger_source: str = "api"
    scheduled_task_run_id: str | None = None
    attempts: dict[str, int] = field(default_factory=dict)
    repair_feedback: dict[str, str] = field(default_factory=dict)
    last_failure_details: dict[str, str] = field(default_factory=dict)
    non_repairable_steps: set[str] = field(default_factory=set)
    artifact_context: dict[str, Any] = field(default_factory=dict)
    last_agent_candidate: dict[str, dict[str, str]] = field(default_factory=dict)
    created_worktree_path: str | None = None
    created_worktree_branch: str | None = None
    created_worktree_host_id: str | None = None
    on_complete: Callable[[str, str, str | None], Awaitable[None]] | None = None


@dataclass
class _PendingGate:
    session_id: str
    step_id: str
    questions: list[dict[str, Any]]
    event: asyncio.Event = field(default_factory=asyncio.Event)
    action: str | None = None
    content: dict[str, Any] | None = None


ExecFn = Callable[..., Awaitable[HostExecOutcome]]
AgentStepFn = Callable[
    [_RunContext, Mapping[str, Any], Mapping[str, str], str],
    Awaitable[tuple[bool, str, str | None]],
]
SubworkflowFn = Callable[
    [_RunContext, str, str | None],
    Awaitable[tuple[bool, str]],
]


class WorkflowRunner:
    """Executes deterministic OmniGent 0.25 workflows against ``SessionJournalStore``."""

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        journal_store: SessionJournalStore,
        host_registry: HostRegistry | None = None,
        exec_fn: ExecFn | None = None,
        agent_step_fn: AgentStepFn | None = None,
        subworkflow_fn: SubworkflowFn | None = None,
    ) -> None:
        self._conversations = conversation_store
        self._journal = journal_store
        self._host_registry = host_registry
        self._exec_fn = exec_fn or self._default_exec
        self._agent_step_fn = agent_step_fn or self._default_agent_step
        self._subworkflow_fn = subworkflow_fn or self._default_subworkflow
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._gates: dict[str, _PendingGate] = {}
        self._deferred_by_host: dict[str, list[asyncio.Event]] = {}
        self._active_child_sessions: dict[str, str] = {}
        if host_registry is not None and hasattr(host_registry, "add_display_wake_listener"):
            host_registry.add_display_wake_listener(self.on_host_display_wake)
        _ACTIVE_RUNNERS.add(self)

    async def on_host_display_wake(self, host_id: str, _display_state: str = "awake") -> None:
        """Resume any check steps parked on *host_id* waiting for display wake."""
        waiters = self._deferred_by_host.pop(host_id, [])
        for waiter in waiters:
            waiter.set()

    def resolve_gate(
        self,
        elicitation_id: str,
        *,
        action: str,
        content: Mapping[str, Any] | None = None,
        expected_session_id: str | None = None,
    ) -> bool:
        """Deliver a human decision for a parked ``gate`` step."""
        gate = self._gates.get(elicitation_id)
        if gate is None:
            return False
        if expected_session_id is not None and gate.session_id != expected_session_id:
            return False
        gate.action = action
        gate.content = dict(content) if content is not None else None
        gate.event.set()
        return True

    def start_run(
        self,
        *,
        session_id: str,
        workflow_id: str,
        host_id: str | None,
        workspace: str,
        user_id: str | None = None,
        inputs: Mapping[str, Any] | None = None,
        trigger_source: str = "api",
        scheduled_task_run_id: str | None = None,
        on_complete: Callable[[str, str, str | None], Awaitable[None]] | None = None,
    ) -> asyncio.Task[None]:
        """Launch a background task executing the current deterministic plan of *session_id*."""
        ctx = _RunContext(
            session_id=session_id,
            workflow_id=workflow_id,
            host_id=host_id,
            workspace=workspace,
            user_id=user_id,
            inputs=dict(inputs or {}),
            trigger_source=trigger_source,
            scheduled_task_run_id=scheduled_task_run_id,
            on_complete=on_complete,
        )
        task = asyncio.create_task(self._run_session(ctx), name=f"workflow-run-{session_id[:8]}")
        self._tasks[session_id] = task
        task.add_done_callback(lambda _t: self._tasks.pop(session_id, None))
        return task

    async def shutdown(self) -> None:
        """Cancel all in-flight runner tasks cleanly on server shutdown."""
        _ACTIVE_RUNNERS.discard(self)
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._active_child_sessions.clear()

    async def _default_exec(
        self,
        *,
        host_id: str,
        cwd: str,
        commands: Sequence[str],
        env: Mapping[str, str] | None,
        timeout_s: int,
        display_policy: str,
        user_id: str | None,
    ) -> HostExecOutcome:
        if self._host_registry is None:
            raise HostExecError("no host registry configured on this server")
        return await exec_command_on_host(
            self._host_registry,
            host_id,
            cwd=cwd,
            commands=commands,
            env=env,
            timeout_s=timeout_s,
            display_policy=display_policy,
            user_id=user_id,
        )

    async def _default_agent_step(
        self,
        _ctx: _RunContext,
        step: Mapping[str, Any],
        candidate: Mapping[str, str],
        feedback: str,
    ) -> tuple[bool, str, str | None]:
        """Fallback agent step handler when no session-orchestration hook is attached."""
        goal = str(step.get("goal") or step.get("name") or step["id"])
        summary = (
            f"Scheduled agent step {step['id']} on {candidate['harness']}:{candidate['model']} "
            f"({candidate['effort']})"
        )
        if feedback:
            summary = f"{summary} with repair context"
        return True, f"{summary}: {goal[:160]}", None

    async def _default_subworkflow(
        self,
        ctx: _RunContext,
        workflow_id: str,
        details: str | None,
    ) -> tuple[bool, str]:
        """Load and execute a saved child workflow in a linked child session."""
        from omnigent.server.workflows import open_store as open_workflow_store

        wf_store = open_workflow_store(self._conversations)
        if wf_store is None:
            return False, "workflow storage unavailable for subworkflow"
        child_wf = await asyncio.to_thread(wf_store.get, workflow_id, user_id=ctx.user_id)
        if child_wf is None or not child_wf.steps:
            return False, f"subworkflow {workflow_id!r} not found or empty"
        child_sid = uuid.uuid4().hex
        await asyncio.to_thread(
            self._conversations.create_conversation,
            conversation_id=child_sid,
            title=child_wf.name,
            labels={
                "omnigent.created_by_session_id": ctx.session_id,
                "omnigent.workflow_id": child_wf.id,
            },
        )
        await asyncio.to_thread(
            self._journal.append,
            child_sid,
            "plan",
            {"name": child_wf.name, "source": "workflow", "steps": child_wf.steps},
            workflow_id=child_wf.id,
            idempotency_key=f"wf:{child_sid}:init:plan",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        child_ctx = _RunContext(
            session_id=child_sid,
            workflow_id=child_wf.id,
            host_id=ctx.host_id,
            workspace=ctx.workspace,
            user_id=ctx.user_id,
            inputs={**ctx.inputs, **({"details": details} if details else {})},
            trigger_source=ctx.trigger_source,
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        await self._run_session(child_ctx)
        plan = await asyncio.to_thread(self._journal.current_plan, child_sid)
        if plan is None:
            return False, f"subworkflow {child_wf.name!r} lost its plan"
        [statuses] = await asyncio.to_thread(self._journal.plan_step_statuses, [plan])
        failed = [
            sid for sid, entry in statuses.items() if entry.content.get("status") == "failed"
        ]
        if failed:
            return False, f"subworkflow {child_wf.name!r} failed at {', '.join(failed)}"
        return True, f"Subworkflow {child_wf.name!r} completed (session {child_sid[:8]})"

    async def _run_session(self, ctx: _RunContext) -> None:
        crashed_error: str | None = None
        try:
            await self._run_session_loop(ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            crashed_error = str(exc) or type(exc).__name__
            _logger.exception("WorkflowRunner: session %s crashed", ctx.session_id)
            raise
        finally:
            if ctx.on_complete is not None:
                try:
                    final_status, summary, error = await self._summarize_final_outcome(
                        ctx, crashed_error=crashed_error
                    )
                    await ctx.on_complete(final_status, summary, error)
                except Exception:
                    _logger.exception(
                        "WorkflowRunner: on_complete callback failed for session %s",
                        ctx.session_id,
                    )

    async def _summarize_final_outcome(
        self, ctx: _RunContext, *, crashed_error: str | None = None
    ) -> tuple[str, str, str | None]:
        if crashed_error is not None:
            return "failed", f"Workflow crashed: {crashed_error}", crashed_error
        plan_entry = await asyncio.to_thread(self._journal.current_plan, ctx.session_id)
        if plan_entry is None:
            return "failed", "Workflow session has no plan", "missing_plan"
        steps: list[dict[str, Any]] = list(plan_entry.content.get("steps") or [])
        [statuses] = await asyncio.to_thread(self._journal.plan_step_statuses, [plan_entry])
        status_map = {sid: entry.content.get("status") for sid, entry in statuses.items()}
        if steps and all(status_map.get(s["id"]) == "done" for s in steps):
            return "succeeded", f"All {len(steps)} step(s) completed", None
        failed = [s["id"] for s in steps if status_map.get(s["id"]) == "failed"]
        if failed:
            first = failed[0]
            detail = (
                ctx.last_failure_details.get(first)
                or str(statuses[first].content.get("text") or "step failed")
            )
            return "failed", f"Step `{first}` failed", detail[:500]
        paused = [s["id"] for s in steps if status_map.get(s["id"]) == "needs_input"]
        if paused:
            return "needs_input", f"Paused at gate `{paused[0]}`", None
        return "failed", "Workflow ended before all steps completed", "incomplete"

    async def _run_session_loop(self, ctx: _RunContext) -> None:
        plan_entry = await asyncio.to_thread(self._journal.current_plan, ctx.session_id)
        if plan_entry is None:
            _logger.warning("WorkflowRunner: session %s has no plan", ctx.session_id)
            return
        steps: list[dict[str, Any]] = list(plan_entry.content.get("steps") or [])
        ctx.inputs.setdefault("session_id", ctx.session_id)

        needs_worktree = (
            any(
                str((s.get("agent") or {}).get("worktree") or "").strip().lower() == "create"
                for s in steps
            )
            and not str(ctx.inputs.get("worktree") or "").strip()
        )
        if needs_worktree and self._host_registry is not None and steps:
            from omnigent.host.git_worktree import WorktreeError
            from omnigent.server.routes._host_worktree import (
                WorktreeHostUnavailableError,
                WorktreeProxyError,
                create_worktree_on_host,
            )

            try:
                target_host_id = self._resolve_target_host(ctx, None)
                host_conn = self._host_registry.get(target_host_id)
            except HostExecError as exc:
                first_step_id = str(steps[0]["id"])
                err_msg = f"Failed to resolve host for worktree creation: {exc}"
                ctx.last_failure_details[first_step_id] = err_msg
                await self._record_step_terminal(ctx, first_step_id, 1, ok=False, text=err_msg)
                return
            if host_conn is not None:
                raw_branch = _render_template(
                    str(ctx.inputs.get("target_branch") or ""), ctx.inputs
                ).strip()
                branch_name = _derive_workflow_branch_name(raw_branch, ctx.session_id)
                raw_base = _render_template(
                    str(ctx.inputs.get("handoff_ref") or ctx.inputs.get("base_branch") or ""),
                    ctx.inputs,
                ).strip()
                base_ref = (
                    None if (not raw_base or "${" in raw_base or "{{" in raw_base) else raw_base
                )
                try:
                    created = await create_worktree_on_host(
                        host_registry=self._host_registry,
                        host_conn=host_conn,
                        repo_path=ctx.workspace,
                        branch_name=branch_name,
                        base_branch=base_ref,
                    )
                except (WorktreeProxyError, WorktreeHostUnavailableError, WorktreeError) as exc:
                    first_step_id = str(steps[0]["id"])
                    err_msg = f"Failed to create isolated worktree: {exc}"
                    ctx.last_failure_details[first_step_id] = err_msg
                    await self._record_step_terminal(
                        ctx, first_step_id, 1, ok=False, text=err_msg[:300]
                    )
                    return
                wt_dir = created.workspace or created.worktree_path
                ctx.inputs["worktree"] = wt_dir
                ctx.inputs["target_branch"] = created.branch
                ctx.created_worktree_path = created.worktree_path
                ctx.created_worktree_branch = created.branch
                ctx.created_worktree_host_id = target_host_id
                await asyncio.to_thread(
                    self._journal.append,
                    ctx.session_id,
                    "note",
                    {
                        "body": (
                            f"Created isolated worktree `{wt_dir}` on branch `{created.branch}`."
                        ),
                    },
                    idempotency_key=f"wf:{ctx.session_id}:init:worktree",
                    scheduled_task_run_id=ctx.scheduled_task_run_id,
                )

        while True:
            [statuses] = await asyncio.to_thread(self._journal.plan_step_statuses, [plan_entry])
            status_map = {sid: entry.content.get("status") for sid, entry in statuses.items()}
            if all(status_map.get(s["id"]) == "done" for s in steps):
                if ctx.created_worktree_path and self._host_registry is not None:
                    from omnigent.server.routes._host_worktree import remove_worktree_on_host

                    host_conn = self._host_registry.get(ctx.created_worktree_host_id or "")
                    if host_conn is not None:
                        with contextlib.suppress(Exception):
                            await remove_worktree_on_host(
                                host_registry=self._host_registry,
                                host_conn=host_conn,
                                worktree_path=ctx.created_worktree_path,
                                branch=ctx.created_worktree_branch,
                                delete_branch=True,
                            )
                return
            ready = [
                step
                for step in steps
                if status_map.get(step["id"]) not in ("done", "started", "needs_input", "failed")
                and all(status_map.get(dep) == "done" for dep in step.get("depends_on", ()))
            ]
            if not ready:
                return
            results = await asyncio.gather(
                *(self._execute_step(ctx, step) for step in ready),
                return_exceptions=False,
            )
            rewound = False
            for step, (ok, message) in zip(ready, results, strict=True):
                if ok:
                    continue
                on_fail = step.get("on_fail")
                step_id = step["id"]
                if step_id in ctx.non_repairable_steps:
                    continue
                attempt = ctx.attempts.get(step_id, 1)
                if on_fail and attempt < int(on_fail.get("max_attempts", 2)):
                    goto_step = str(on_fail["goto"])
                    next_attempt = attempt + 1
                    detail = ctx.last_failure_details.pop(step_id, "") or message
                    ctx.repair_feedback[goto_step] = (
                        f"Attempt {attempt} failed at step '{step_id}':\n{detail}"
                    )
                    await asyncio.to_thread(
                        self._journal.rewind_subgraph_for_retry,
                        ctx.session_id,
                        failed_step=step_id,
                        goto_step=goto_step,
                        attempt=next_attempt,
                        idempotency_key=f"wf:{ctx.session_id}:{step_id}:rewind:a{next_attempt}",
                        scheduled_task_run_id=ctx.scheduled_task_run_id,
                    )
                    rewound = True
                    break
            if not rewound:
                [after_statuses] = await asyncio.to_thread(
                    self._journal.plan_step_statuses, [plan_entry]
                )
                if any(
                    entry.content.get("status") == "failed" for entry in after_statuses.values()
                ):
                    return

    def _resolve_target_host(self, ctx: _RunContext, requested: str | None) -> str:
        conns = _online_host_connections(self._host_registry)
        if requested and requested not in ("auto", "session"):
            target = requested.strip().lower()
            for conn in conns:
                if requested == conn.host_id or conn.hello.name.strip().lower() == target:
                    return conn.host_id
            return requested
        if ctx.host_id:
            target = ctx.host_id.strip().lower()
            for conn in conns:
                if ctx.host_id == conn.host_id or conn.hello.name.strip().lower() == target:
                    return conn.host_id
            return ctx.host_id
        if conns:
            return conns[0].host_id
        raise HostExecError("no target host available for check step")

    async def _execute_step(self, ctx: _RunContext, step: Mapping[str, Any]) -> tuple[bool, str]:
        step_id = str(step["id"])
        step_kind = str(step.get("kind") or "agent")
        attempt = ctx.attempts.get(step_id, 0) + 1
        ctx.attempts[step_id] = attempt

        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "status",
            {"status": "started"},
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:started",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )

        if step_kind == "check":
            return await self._execute_check_step(ctx, step, attempt)
        if step_kind == "gate":
            return await self._execute_gate_step(ctx, step, attempt)
        if step_kind == "subworkflow":
            return await self._execute_subworkflow_step(ctx, step, attempt)
        return await self._execute_agent_step(ctx, step, attempt)

    _protected_retry_delays_s: tuple[float, ...] = (2.0, 5.0, 10.0)

    async def _exec_protected_snapshot_with_retry(
        self,
        ctx: _RunContext,
        *,
        host_id: str,
        cwd: str,
    ) -> HostExecOutcome:
        """Run ``_PROTECTED_SNAPSHOT_CMD`` with bounded backoff on transient host-offline blips."""
        delays = self._protected_retry_delays_s
        attempt_idx = 0
        while True:
            try:
                return await self._exec_fn(
                    host_id=host_id,
                    cwd=cwd,
                    commands=[_PROTECTED_SNAPSHOT_CMD],
                    env=None,
                    timeout_s=30,
                    display_policy="none",
                    user_id=ctx.user_id,
                )
            except HostExecError as exc:
                low = str(exc).lower()
                is_transient = any(
                    tok in low
                    for tok in ("is offline", "not connected", "disconnected", "timed out")
                )
                if not is_transient or attempt_idx >= len(delays):
                    raise
                delay_s = delays[attempt_idx]
                attempt_idx += 1
                if delay_s > 0:
                    await asyncio.sleep(delay_s)

    async def _snapshot_protected_paths(
        self,
        ctx: _RunContext,
        *,
        host_id: str,
        cwd: str,
        protected_paths: Sequence[str],
    ) -> dict[str, str] | None:
        """Capture status+hash signatures for dirty protected paths before a step runs.

        Returns ``None`` when the host does not return the structured snapshot sentinel
        (for example, in unit tests with a static porcelain stub), so callers fall back
        to flagging any dirty protected path reported after the step.
        """
        if not protected_paths:
            return None
        snap = await self._exec_protected_snapshot_with_retry(ctx, host_id=host_id, cwd=cwd)
        if snap.status != "ok":
            return None
        parsed = _parse_protected_snapshot(snap.stdout)
        if parsed is None:
            return None
        return {
            path: sig
            for path, sig in parsed.items()
            if any(path == p or path.startswith(p) for p in protected_paths)
        }

    async def _check_protected_paths(
        self,
        ctx: _RunContext,
        *,
        host_id: str,
        cwd: str,
        protected_paths: Sequence[str],
        baseline: Mapping[str, str] | None = None,
    ) -> str | None:
        """Return an error message if any protected path changed during the step."""
        if not protected_paths:
            return None
        diff_check = await self._exec_protected_snapshot_with_retry(ctx, host_id=host_id, cwd=cwd)
        if diff_check.status != "ok":
            return None
        parsed = _parse_protected_snapshot(diff_check.stdout)
        if parsed is not None:
            current = {
                path: sig
                for path, sig in parsed.items()
                if any(path == p or path.startswith(p) for p in protected_paths)
            }
            if baseline is not None:
                hits = sorted(
                    path for path, sig in current.items() if baseline.get(path) != sig
                )
            else:
                hits = sorted(current.keys())
        else:
            touched: list[str] = []
            for raw_line in diff_check.stdout.splitlines():
                if not raw_line.strip():
                    continue
                # Handle both ``git status --porcelain`` (``XY path``) and raw path lines.
                path = (
                    raw_line[3:].strip()
                    if len(raw_line) > 3 and raw_line[2] == " "
                    else raw_line.strip()
                )
                if " -> " in path:
                    path = path.split(" -> ", 1)[1].strip()
                path = path.strip('"')
                if path:
                    touched.append(path)
            hits = [
                path
                for path in touched
                if any(path == p or path.startswith(p) for p in protected_paths)
            ]
        if hits:
            return f"protected paths modified: {', '.join(hits)}"
        return None

    async def _execute_check_step(
        self, ctx: _RunContext, step: Mapping[str, Any], attempt: int
    ) -> tuple[bool, str]:
        step_id = str(step["id"])
        cfg = step.get("check") or {}
        host_id = self._resolve_target_host(ctx, cfg.get("host"))
        cwd = _render_template(str(cfg.get("cwd") or ctx.workspace), ctx.inputs)
        if not cwd.strip() or "${inputs." in cwd or "{{inputs." in cwd:
            cwd = ctx.workspace
        commands = [_render_template(cmd, ctx.inputs) for cmd in cfg.get("commands", ())]
        env = {k: _render_template(v, ctx.inputs) for k, v in (cfg.get("env") or {}).items()}
        timeout_s = int(cfg.get("timeout_s") or 600)
        display_policy = str(cfg.get("display_policy") or "none")

        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "dispatch",
            {
                "step": step_id,
                "attempt": attempt,
                "step_kind": "check",
                "target_host": host_id,
            },
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:dispatch",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )

        protected = list(cfg.get("protected_paths") or ())
        protected_baseline: dict[str, str] | None = None
        if protected:
            with contextlib.suppress(HostExecError):
                protected_baseline = await self._snapshot_protected_paths(
                    ctx, host_id=host_id, cwd=cwd, protected_paths=protected
                )

        wake_cycle = 0
        while True:
            try:
                outcome = await self._exec_fn(
                    host_id=host_id,
                    cwd=cwd,
                    commands=commands,
                    env=env,
                    timeout_s=timeout_s,
                    display_policy=display_policy,
                    user_id=ctx.user_id,
                )
            except HostExecError as exc:
                msg = str(exc)
                await self._record_step_terminal(ctx, step_id, attempt, ok=False, text=msg)
                return False, msg

            if outcome.status == "deferred_display":
                wake_cycle += 1
                await asyncio.to_thread(
                    self._journal.append,
                    ctx.session_id,
                    "note",
                    {
                        "body": (
                            f"Display is {outcome.display_state or 'asleep'} on {host_id}; "
                            "parked for automatic resume on next screen wake/unlock."
                        )
                    },
                    step=step_id,
                    idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:defer:{wake_cycle}",
                    scheduled_task_run_id=ctx.scheduled_task_run_id,
                )
                waiter = asyncio.Event()
                self._deferred_by_host.setdefault(host_id, []).append(waiter)
                await waiter.wait()
                continue
            break

        # Verify declared artifacts and protected paths when command succeeded.
        error_msg = outcome.error
        ok = outcome.status == "ok" and (outcome.exit_code in (0, None))
        artifacts = [_render_template(a, ctx.inputs) for a in (cfg.get("artifacts") or ())]
        if ok and artifacts:
            missing = [a for a in artifacts if not Path(a).expanduser().exists()]
            if missing:
                ok = False
                error_msg = f"missing required artifacts: {', '.join(missing)}"
            else:
                for artifact in artifacts:
                    if artifact.endswith(".json"):
                        with contextlib.suppress(OSError, json.JSONDecodeError):
                            loaded = json.loads(Path(artifact).expanduser().read_text("utf-8"))
                            if isinstance(loaded, dict):
                                ctx.artifact_context.update(loaded)

        if ok and protected:
            try:
                violation = await self._check_protected_paths(
                    ctx,
                    host_id=host_id,
                    cwd=cwd,
                    protected_paths=protected,
                    baseline=protected_baseline,
                )
                if violation:
                    ok = False
                    error_msg = violation
            except HostExecError as exc:
                ok = False
                error_msg = f"protected_paths verification failed: {exc}"

        if not ok:
            if outcome.exit_code == EX_NOPERM:
                ctx.non_repairable_steps.add(step_id)
                await asyncio.to_thread(
                    self._journal.append,
                    ctx.session_id,
                    "note",
                    {
                        "body": (
                            f"Step `{step_id}` blocked by non-repairable host environment or "
                            f"permission error (exit {EX_NOPERM}); skipping on_fail LLM retry."
                        )
                    },
                    step=step_id,
                    idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:noperm",
                    scheduled_task_run_id=ctx.scheduled_task_run_id,
                )
            parts: list[str] = []
            if outcome.exit_code is not None:
                parts.append(f"exit_code: {outcome.exit_code}")
            if error_msg:
                parts.append(f"error: {error_msg}")
            if artifacts:
                parts.append(f"artifacts: {', '.join(artifacts)}")
            stdout_tail = outcome.stdout.strip()[-_MAX_FEEDBACK_STDOUT_CHARS:]
            stderr_tail = outcome.stderr.strip()[-_MAX_FEEDBACK_STDERR_CHARS:]
            if stdout_tail:
                parts.append(f"stdout:\n{stdout_tail}")
            if stderr_tail:
                parts.append(f"stderr:\n{stderr_tail}")
            ctx.last_failure_details[step_id] = "\n".join(parts) if parts else "check failed"

        out_tail = (outcome.stdout or "").strip()[-4000:]
        err_tail = (outcome.stderr or "").strip()[-2000:]
        check_metrics = {
            k: v for k, v in (("stdout_tail", out_tail), ("stderr_tail", err_tail)) if v
        }
        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "dispatch_result",
            {
                "step": step_id,
                "attempt": attempt,
                "exit_code": outcome.exit_code,
                "duration_ms": outcome.duration_ms,
                **({"artifacts": artifacts} if artifacts else {}),
                **({"error": error_msg} if error_msg else {}),
                **({"metrics": check_metrics} if check_metrics else {}),
            },
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:result",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        fail_stderr = outcome.stderr.strip()[-300:] if outcome.stderr else ""
        fail_stdout = outcome.stdout.strip()[-300:] if outcome.stdout else ""
        summary = (
            f"Check passed ({outcome.duration_ms} ms)"
            if ok
            else (fail_stderr or fail_stdout or error_msg or f"exit {outcome.exit_code}")[:300]
        )
        await self._record_step_terminal(ctx, step_id, attempt, ok=ok, text=summary)
        return ok, summary

    async def _execute_gate_step(
        self, ctx: _RunContext, step: Mapping[str, Any], attempt: int
    ) -> tuple[bool, str]:
        step_id = str(step["id"])
        cfg = step.get("gate") or {}
        auto_pass_when = cfg.get("auto_pass_when")
        if isinstance(auto_pass_when, str) and _evaluate_auto_pass(
            auto_pass_when, {**ctx.inputs, **ctx.artifact_context}
        ):
            msg = f"Auto-passed gate ({auto_pass_when})"
            await self._record_step_terminal(ctx, step_id, attempt, ok=True, text=msg)
            return True, msg

        questions = normalize_questions(cfg.get("questions") or [])
        idem = f"wf:{ctx.session_id}:{step_id}:a{attempt}:gate"
        elicitation_id = workflow_elicitation_id(ctx.session_id, idem)
        pending = _PendingGate(session_id=ctx.session_id, step_id=step_id, questions=questions)
        self._gates[elicitation_id] = pending

        # Server-authorized gate bypasses agent-tool _require_attended_session so async
        # release/merge workflows can pause cleanly for human approval in Inbox & Buzz.
        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "status",
            {"status": "needs_input", "text": status_text(questions)},
            step=step_id,
            idempotency_key=f"{idem}:needs_input",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        with contextlib.suppress(Exception):
            await session_stream.publish_event(
                ctx.session_id,
                ElicitationRequestEvent(
                    elicitation_id=elicitation_id,
                    params=ElicitationRequestParams(
                        message=status_text(questions),
                        requested_schema=question_form(questions),
                    ),
                ),
            )

        timeout_s = int(cfg.get("timeout_s") or 86400)
        try:
            await asyncio.wait_for(pending.event.wait(), timeout=float(timeout_s))
        except TimeoutError:
            msg = f"Gate timed out after {timeout_s}s"
            await self._record_step_terminal(ctx, step_id, attempt, ok=False, text=msg)
            return False, msg
        finally:
            self._gates.pop(elicitation_id, None)

        if (pending.action or "").lower() in _DECLINE_ACTIONS:
            msg = f"Gate declined ({pending.action})"
            await self._record_step_terminal(ctx, step_id, attempt, ok=False, text=msg)
            return False, msg

        answers = answers_from_content(questions, pending.content)
        chosen = [a["answer"] for a in answers if a["answer"]]
        if any(ans.lower() in _DECLINE_LABELS for ans in chosen):
            msg = f"Gate rejected: {', '.join(chosen)}"
            await self._record_step_terminal(ctx, step_id, attempt, ok=False, text=msg)
            return False, msg

        msg = f"Approved ({', '.join(chosen) or 'accepted'})"
        await self._record_step_terminal(ctx, step_id, attempt, ok=True, text=msg)
        return True, msg

    async def _execute_agent_step(
        self, ctx: _RunContext, step: Mapping[str, Any], attempt: int
    ) -> tuple[bool, str]:
        step_id = str(step["id"])
        agent_cfg = dict(step.get("agent") or {})
        agent_cfg["role_profile"] = _resolve_role_profile(agent_cfg, ctx.inputs)
        feedback = ctx.repair_feedback.pop(step_id, "")
        if bool(agent_cfg.get("only_on_retry")) and attempt == 1 and not feedback:
            msg = "Passed through (only_on_retry, attempt 1)"
            await asyncio.to_thread(
                self._journal.append,
                ctx.session_id,
                "note",
                {
                    "body": (
                        f"Skipped repair-only agent step `{step_id}` "
                        "on attempt 1 (no prior failure)."
                    )
                },
                step=step_id,
                idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:passthrough",
                scheduled_task_run_id=ctx.scheduled_task_run_id,
            )
            await self._record_step_terminal(ctx, step_id, attempt, ok=True, text=msg)
            return True, msg

        on_fail = step.get("on_fail") or {}
        candidate = resolve_role_candidate(
            agent_cfg,
            attempt=attempt,
            max_attempts=int(on_fail.get("max_attempts") or 1),
            is_background=ctx.trigger_source in ("automation", "buzz_bridge"),
        )
        started = time.monotonic()
        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "dispatch",
            {
                "step": step_id,
                "attempt": attempt,
                "step_kind": "agent",
                **({"target_host": ctx.host_id} if ctx.host_id else {}),
            },
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:dispatch",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        effective_step: dict[str, Any] = {**step, "agent": agent_cfg}
        wt_mode = str(agent_cfg.get("worktree") or "").strip().lower()
        existing_wt = _render_template(str(ctx.inputs.get("worktree") or ""), ctx.inputs).strip()
        if (
            wt_mode != "none"
            and (wt_mode in ("create", "reuse") or existing_wt)
            and not agent_cfg.get("cwd")
            and existing_wt
            and "${inputs." not in existing_wt
            and "{{inputs." not in existing_wt
        ):
            agent_cfg = {**agent_cfg, "cwd": existing_wt}
            effective_step["agent"] = agent_cfg

        raw_input_protected = ctx.inputs.get("protected_paths")
        protected: list[str] = list(agent_cfg.get("protected_paths") or ())
        if isinstance(raw_input_protected, Sequence) and not isinstance(raw_input_protected, str):
            protected.extend(str(p) for p in raw_input_protected if str(p).strip())
        protected_baseline: dict[str, str] | None = None
        if protected:
            with contextlib.suppress(HostExecError):
                target_host = self._resolve_target_host(ctx, agent_cfg.get("host"))
                cwd = _render_template(str(agent_cfg.get("cwd") or ctx.workspace), ctx.inputs)
                protected_baseline = await self._snapshot_protected_paths(
                    ctx, host_id=target_host, cwd=cwd, protected_paths=protected
                )

        ok, summary, child_sid = await self._agent_step_fn(
            ctx, effective_step, candidate, feedback
        )
        used_candidate = ctx.last_agent_candidate.pop(step_id, candidate)

        # Enforce protected paths after agent execution when configured.
        if ok and protected:
            try:
                target_host = self._resolve_target_host(ctx, agent_cfg.get("host"))
                cwd = _render_template(str(agent_cfg.get("cwd") or ctx.workspace), ctx.inputs)
                violation = await self._check_protected_paths(
                    ctx,
                    host_id=target_host,
                    cwd=cwd,
                    protected_paths=protected,
                    baseline=protected_baseline,
                )
                if violation:
                    ok = False
                    summary = violation
            except HostExecError as exc:
                ok = False
                summary = f"protected_paths verification failed: {exc}"

        if not ok:
            ctx.last_failure_details[step_id] = summary[:2000]

        duration_ms = int((time.monotonic() - started) * 1000)
        extra_metrics: dict[str, Any] = {}
        for mkey in ("input_tokens", "output_tokens", "total_tokens", "api_equivalent_usd"):
            if mkey in used_candidate and used_candidate[mkey] is not None:
                extra_metrics[mkey] = used_candidate[mkey]
        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "dispatch_result",
            {
                "step": step_id,
                "attempt": attempt,
                "duration_ms": duration_ms,
                **({"session_id": child_sid} if child_sid else {}),
                "metrics": {
                    "harness": used_candidate["harness"],
                    "model": used_candidate["model"],
                    "effort": used_candidate["effort"],
                    **extra_metrics,
                },
                **({"error": summary[:1000]} if not ok else {}),
            },
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:result",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )
        if child_sid:
            outcome_label = "completed" if ok else "failed"
            await asyncio.to_thread(
                self._journal.append,
                ctx.session_id,
                "note",
                {
                    "body": (
                        f"Worker session `{child_sid}` "
                        f"({used_candidate['harness']}:{used_candidate['model']}) "
                        f"{outcome_label}: {summary[:300]}"
                    )
                },
                step=step_id,
                idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:worker",
                scheduled_task_run_id=ctx.scheduled_task_run_id,
            )
        await self._record_step_terminal(ctx, step_id, attempt, ok=ok, text=summary[:300])
        return ok, summary

    async def _execute_subworkflow_step(
        self, ctx: _RunContext, step: Mapping[str, Any], attempt: int
    ) -> tuple[bool, str]:
        step_id = str(step["id"])
        cfg = step.get("subworkflow") or {}
        sub_id = str(cfg["workflow_id"])
        details = cfg.get("details")
        ok, summary = await self._subworkflow_fn(ctx, sub_id, details)
        await self._record_step_terminal(ctx, step_id, attempt, ok=ok, text=summary[:300])
        return ok, summary

    async def _record_step_terminal(
        self,
        ctx: _RunContext,
        step_id: str,
        attempt: int,
        *,
        ok: bool,
        text: str,
    ) -> None:
        status = "done" if ok else "failed"
        await asyncio.to_thread(
            self._journal.append,
            ctx.session_id,
            "status",
            {"status": status, "text": text or status},
            step=step_id,
            idempotency_key=f"wf:{ctx.session_id}:{step_id}:a{attempt}:{status}",
            scheduled_task_run_id=ctx.scheduled_task_run_id,
        )


def _launch_args_for_agent_step(harness: str, *, read_only: bool) -> list[str] | None:
    """Return unattended native CLI launch args for a workflow agent step."""
    if harness == "codex-native":
        if read_only:
            return ["--sandbox", "read-only", "--ask-for-approval", "never"]
        return ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]
    if harness == "claude-native":
        if read_only:
            return ["--permission-mode", "plan"]
        return ["--permission-mode", "bypassPermissions"]
    if harness == "antigravity-native":
        return ["--no-server", "--dangerously-skip-permissions"]
    return None


_LINEAR_ISSUE_ID_RE = re.compile(r"\b(SPE-\d+)\b")
_VALIDATED_PRD_PATH_RE = re.compile(r"omnigent-factory/docs/prds/([a-z0-9_-]+\.md)", re.IGNORECASE)
_LINEAR_SPEC_CACHE: dict[str, tuple[float, str]] = {}
_LINEAR_API_KEY_CACHE: dict[str, str | None] = {}
_LINEAR_SPEC_TTL_S = 60.0
_MAX_INLINED_SPEC_CHARS = 12_000


def _get_linear_api_key() -> str | None:
    """Resolve Linear API key from env or macOS Keychain (cached; disabled under pytest)."""
    import os
    import subprocess

    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    if "key" in _LINEAR_API_KEY_CACHE:
        return _LINEAR_API_KEY_CACHE["key"]
    env_key = (os.environ.get("LINEAR_API_KEY") or "").strip()
    if env_key:
        _LINEAR_API_KEY_CACHE["key"] = env_key
        return env_key
    key: str | None = None
    try:
        proc = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-s",
                "omnigent-factory-linear",
                "-a",
                "linear_api_key",
                "-w",
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            key = proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        key = None
    _LINEAR_API_KEY_CACHE["key"] = key
    return key


def _fetch_linear_issue_and_prd(issue_id: str) -> str:
    """Best-effort cached lookup of a Linear issue description and its Project PRD Document."""
    import urllib.request

    now = time.monotonic()
    cached = _LINEAR_SPEC_CACHE.get(issue_id)
    if cached is not None and (now - cached[0]) < _LINEAR_SPEC_TTL_S:
        return cached[1]
    key = _get_linear_api_key()
    if not key:
        return ""
    query = (
        "query($id: String!) { "
        "issue(id: $id) { "
        "identifier title url description "
        "project { name documents(first: 10) { nodes { title url content } } } "
        "} }"
    )
    try:
        req = urllib.request.Request(
            "https://api.linear.app/graphql",
            data=json.dumps({"query": query, "variables": {"id": issue_id}}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": key},
        )
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return ""
    issue = (payload.get("data") or {}).get("issue")
    if not isinstance(issue, dict):
        return ""
    sections: list[str] = []
    ident = str(issue.get("identifier") or issue_id)
    url = str(issue.get("url") or "")
    desc = str(issue.get("description") or "").strip()
    if desc:
        header = f"### Linear Issue `{ident}`" + (f" ({url})" if url else "")
        sections.append(f"{header}\n{desc[:4000]}")
    docs = ((issue.get("project") or {}).get("documents") or {}).get("nodes") or []
    preferred = next(
        (
            d
            for d in docs
            if isinstance(d, dict)
            and "validated factory prd" in str(d.get("title") or "").lower()
        ),
        None,
    ) or next(
        (d for d in docs if isinstance(d, dict) and "prd" in str(d.get("title") or "").lower()),
        None,
    )
    if preferred and str(preferred.get("content") or "").strip():
        d_title = str(preferred.get("title") or "Project PRD")
        d_url = str(preferred.get("url") or "")
        d_content = str(preferred.get("content") or "").strip()[:_MAX_INLINED_SPEC_CHARS]
        d_hdr = f"### Linear Document: {d_title}" + (f" ({d_url})" if d_url else "")
        sections.append(f"{d_hdr}\n{d_content}")
    combined = "\n\n".join(sections).strip()
    _LINEAR_SPEC_CACHE[issue_id] = (now, combined)
    return combined


def _resolve_external_spec_context(
    goal: str,
    inputs: Mapping[str, Any],
    *,
    prd_root: Path | None = None,
) -> str:
    """Resolve Linear issue/PRD and local Validated PRD context on the server host."""
    haystack = "\n".join(
        str(x)
        for x in (
            goal,
            inputs.get("prompt_or_plan") or "",
            inputs.get("issue_title") or "",
            inputs.get("external_ref") or "",
        )
        if x
    )
    blocks: list[str] = []
    linear_has_prd = False
    m_issue = _LINEAR_ISSUE_ID_RE.search(haystack)
    if m_issue:
        linear_ctx = _fetch_linear_issue_and_prd(m_issue.group(1))
        if linear_ctx:
            blocks.append(linear_ctx)
            linear_has_prd = "### Linear Document:" in linear_ctx

    if not linear_has_prd:
        m_prd = _VALIDATED_PRD_PATH_RE.search(haystack)
        if m_prd:
            filename = Path(m_prd.group(1)).name
            root = prd_root or (Path.home() / "repos" / "omnigent-factory" / "docs" / "prds")
            prd_file = root / filename
            if prd_file.is_file():
                with contextlib.suppress(OSError):
                    text = prd_file.read_text(encoding="utf-8", errors="replace").strip()
                    if text:
                        blocks.append(
                            f"### Validated PRD (`omnigent-factory/docs/prds/{filename}`)\n"
                            f"{text[:_MAX_INLINED_SPEC_CHARS]}"
                        )
    return "\n\n".join(blocks).strip()


def _build_agent_step_prompt(
    ctx: _RunContext,
    step: Mapping[str, Any],
    *,
    feedback: str,
    read_only: bool,
    protected_paths: Sequence[str],
    prd_root: Path | None = None,
) -> str:
    """Compose a concise, structured prompt for a nested workflow agent session."""
    step_name = str(step.get("name") or step["id"])
    goal = _render_template(str(step.get("goal") or ""), ctx.inputs).strip()
    lines: list[str] = [f"# Workflow Step: {step_name} (`{step['id']}`)"]
    if goal:
        lines.append("")
        lines.append(goal)

    relevant_inputs = {
        k: v
        for k, v in ctx.inputs.items()
        if v is not None and not str(k).startswith("_") and len(str(v)) <= 1200
    }
    if relevant_inputs:
        lines.append("")
        lines.append("## Inputs")
        for key, value in relevant_inputs.items():
            lines.append(f"- `{key}`: {value}")

    spec_context = _resolve_external_spec_context(goal, ctx.inputs, prd_root=prd_root)
    if spec_context:
        lines.append("")
        lines.append("## Canonical Spec & Validated PRD (Inlined from Server)")
        lines.append(spec_context)

    if read_only:
        lines.append("")
        lines.append(
            "## Mode\n"
            "This step is **read-only**. Do not modify repository files or run mutating commands."
        )
        if (
            step.get("on_fail") is not None
            or "review" in str(step.get("id") or "").lower()
            or "verdict" in goal.lower()
        ):
            lines.append(
                "End your final response with a standalone line: `VERDICT: APPROVE` or "
                "`VERDICT: REJECT` (followed by concrete defects if rejecting)."
            )
    else:
        lines.append("")
        lines.append(
            "## Unattended Execution\n"
            "This step runs unattended with a strict step timeout. Do NOT call "
            "`request_user_input` or pause for interactive questions unless blocked by a "
            "destructive/security boundary; follow the Linear spec, inlined Validated PRD, "
            "and repository docs autonomously."
        )

    if protected_paths:
        lines.append("")
        lines.append(
            f"## Protected Paths\nDo NOT modify any of these paths: {', '.join(protected_paths)}"
        )

    if feedback:
        lines.append("")
        lines.append("## Repair Feedback (Prior Failure)")
        lines.append(feedback)
        lines.append("")
        lines.append("Fix the root cause of the failure above and verify your change.")

    return "\n".join(lines).strip()


def _list_agents_by_harness(agent_store: Any, agent_cache: Any | None = None) -> dict[str, str]:
    """Return a ``{harness: agent_id}`` map of server agents."""
    by_harness: dict[str, str] = {}
    list_fn = getattr(agent_store, "list", None) or getattr(agent_store, "list_agents", None)
    if agent_store is None or list_fn is None:
        return by_harness
    after: str | None = None
    for _ in range(10):
        page = list_fn(limit=100, after=after)
        items = getattr(page, "data", page) or []
        for agent in items:
            agent_id = getattr(agent, "id", None)
            if not isinstance(agent_id, str) or not agent_id:
                continue
            harness = getattr(agent, "harness", None)
            if not harness and agent_cache is not None and getattr(agent, "bundle_location", None):
                with contextlib.suppress(Exception):
                    loaded = agent_cache.load(
                        agent_id,
                        agent.bundle_location,
                        expand_env=bool(getattr(agent, "operator_authored", False)),
                    )
                    executor = getattr(getattr(loaded, "spec", None), "executor", None)
                    harness = getattr(executor, "harness_kind", None)
            if not harness:
                name = str(getattr(agent, "name", "") or "")
                if name.endswith("-native-ui"):
                    harness = name.removesuffix("-ui")
            if isinstance(harness, str) and harness:
                by_harness.setdefault(harness, agent_id)
        if not getattr(page, "has_more", False) or not items:
            break
        after = getattr(items[-1], "id", None)
        if not after:
            break
    return by_harness


def _online_host_connections(host_registry: HostRegistry | None) -> list[Any]:
    """Return live ``HostConnection`` objects using ``HostRegistry``'s public API."""
    if host_registry is None:
        return []
    conns: list[Any] = []
    for online_id in host_registry.online_host_ids():
        conn = host_registry.get(online_id)
        if conn is not None:
            conns.append(conn)
    return conns


def _resolve_target_host_id(
    host_registry: HostRegistry | None,
    ctx: _RunContext,
    requested: str | None,
) -> tuple[str | None, Mapping[str, Any]]:
    """Resolve ``(host_id, configured_harnesses)`` for a workflow agent step."""
    hosts = _online_host_connections(host_registry)
    if requested and requested not in ("auto", "session"):
        target = requested.strip().lower()
        for conn in hosts:
            if requested == conn.host_id or conn.hello.name.strip().lower() == target:
                return conn.host_id, conn.hello.configured_harnesses or {}
        return requested, {}
    if ctx.host_id:
        target = ctx.host_id.strip().lower()
        for conn in hosts:
            if ctx.host_id == conn.host_id or conn.hello.name.strip().lower() == target:
                return conn.host_id, conn.hello.configured_harnesses or {}
        return ctx.host_id, {}
    if hosts:
        return hosts[0].host_id, hosts[0].hello.configured_harnesses or {}
    return None, {}


def _split_agy_model_and_effort(model: str, effort: str | None) -> tuple[str, str | None]:
    """Split and clamp an ``antigravity-native`` model slug into ``(cli_model, effort)``."""
    raw = (model or "gemini-4-neon-high").strip()
    cli_model = raw
    raw_effort = (effort or "").strip().lower() or None
    for suffix in ("-xhigh", "-high", "-medium", "-low"):
        if raw.endswith(suffix):
            cli_model = raw[: -len(suffix)]
            raw_effort = suffix.lstrip("-")
            break
    lower = cli_model.lower()
    if "orchestrator" in lower:
        return cli_model, None
    if "carbon" in lower:
        if raw_effort in ("xhigh", "max"):
            return cli_model, "high"
        if raw_effort in ("low", "medium", "high"):
            return cli_model, raw_effort
        return cli_model, "high"
    if "neon" in lower:
        if raw_effort == "max":
            return cli_model, "xhigh"
        if raw_effort in ("low", "medium", "high", "xhigh"):
            return cli_model, raw_effort
        return cli_model, "high"
    if "hydrogen" in lower:
        if raw_effort == "max":
            return cli_model, "xhigh"
        if raw_effort in ("low", "medium", "high", "xhigh"):
            return cli_model, raw_effort
        return cli_model, "medium"
    return cli_model, (raw_effort or "high")


def _extract_agy_print_text(stdout: str) -> str:
    """Extract the final assistant text from ``agy --print --output-format json`` stdout."""
    text = (stdout or "").strip()
    if not text:
        return ""
    for candidate in (
        text,
        *(line.strip() for line in reversed(text.splitlines()) if line.strip()),
    ):
        if not candidate.startswith("{"):
            continue
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(candidate)
            if isinstance(parsed, Mapping):
                for key in ("result", "response", "text", "output", "content"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    return text


def _extract_agy_print_usage(
    stdout: str,
    *,
    prompt: str,
    reply: str,
    cli_model: str,
) -> dict[str, Any]:
    """Extract or estimate token and API-equivalent USD usage from ``agy --output-format json``."""
    in_tok = 0
    out_tok = 0
    tot_tok = 0
    cost_usd = 0.0
    text = (stdout or "").strip()
    if text:
        for candidate in (
            text,
            *(line.strip() for line in reversed(text.splitlines()) if line.strip()),
        ):
            if not candidate.startswith("{"):
                continue
            with contextlib.suppress(json.JSONDecodeError):
                parsed = json.loads(candidate)
                if not isinstance(parsed, Mapping):
                    continue
                usage = parsed.get("usage") if isinstance(parsed.get("usage"), Mapping) else parsed
                in_tok = max(
                    in_tok,
                    int(
                        usage.get("input_tokens")
                        or usage.get("prompt_tokens")
                        or usage.get("inputTokens")
                        or 0
                    ),
                )
                out_tok = max(
                    out_tok,
                    int(
                        usage.get("output_tokens")
                        or usage.get("completion_tokens")
                        or usage.get("outputTokens")
                        or 0
                    ),
                )
                tot_tok = max(
                    tot_tok,
                    int(usage.get("total_tokens") or usage.get("totalTokens") or 0),
                )
                raw_cost = (
                    parsed.get("total_cost_usd")
                    or parsed.get("cost_usd")
                    or usage.get("cost_usd")
                )
                if isinstance(raw_cost, (int, float)) and raw_cost > 0:
                    cost_usd = max(cost_usd, float(raw_cost))
    if in_tok <= 0 and prompt:
        in_tok = max(1, len(prompt) // 4)
    if out_tok <= 0 and reply:
        out_tok = max(1, len(reply) // 4)
    if tot_tok <= 0:
        tot_tok = in_tok + out_tok
    if cost_usd <= 0.0 and tot_tok > 0:
        low_m = cli_model.lower()
        # Gemini 4 Carbon / Pro vs Neon / Flash API-equivalent rates per 1M tokens.
        if "carbon" in low_m:
            in_rate, out_rate = 2.00, 12.00
        elif "hydrogen" in low_m or "lite" in low_m:
            in_rate, out_rate = 0.15, 0.60
        else:
            in_rate, out_rate = 0.50, 3.00
        cost_usd = round(((in_tok * in_rate) + (out_tok * out_rate)) / 1_000_000.0, 6)
    return {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": tot_tok,
        "api_equivalent_usd": round(cost_usd, 6),
    }


async def _run_headless_agy_fallback(
    *,
    host_registry: HostRegistry | None,
    host_id: str,
    cwd: str,
    selected: Mapping[str, str],
    prompt: str,
    read_only: bool,
    has_on_fail: bool = False,
    timeout_s: float,
    user_id: str | None,
    main_workspace: str | None = None,
    telemetry_out: dict[str, Any] | None = None,
) -> tuple[bool, str] | None:
    """Run headless ``agy --print`` via ``host.exec_command`` without spawning a TUI session."""
    del has_on_fail
    if host_registry is None:
        return None
    cli_model, cli_effort = _split_agy_model_and_effort(
        str(selected.get("model") or ""),
        selected.get("effort"),
    )
    encoded_prompt = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    agy_args = [
        "agy",
        "--no-server",
        "--output-format",
        "json",
        "--mode",
        "auto",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--model",
        cli_model,
    ]
    if cli_effort:
        agy_args.extend(["--effort", cli_effort])
    if read_only:
        agy_args.append("--sandbox")
    if (
        main_workspace
        and main_workspace.strip()
        and main_workspace.rstrip("/") != cwd.rstrip("/")
    ):
        agy_args.extend(["--add-dir", main_workspace])
    clamped_timeout = max(30, min(int(timeout_s), 2400))
    agy_args.extend(["--print-timeout", f"{clamped_timeout}s"])
    cmd = (
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; '
        f"PROMPT=$(printf %s {shlex.quote(encoded_prompt)} | base64 --decode); "
        f'{shlex.join(agy_args)} --print="$PROMPT"'
    )
    try:
        outcome = await exec_command_on_host(
            host_registry,
            host_id,
            cwd=cwd,
            commands=[cmd],
            timeout_s=clamped_timeout,
            display_policy="none",
            user_id=user_id,
        )
    except HostExecError as exc:
        _logger.warning(
            "WorkflowRunner: headless agy unavailable on %s: %s", host_id, exc
        )
        return None
    if outcome.status != "ok" or outcome.exit_code not in (0, None):
        err = (outcome.stderr or outcome.error or f"exit {outcome.exit_code}").strip()
        _logger.warning(
            "WorkflowRunner: headless agy failed on %s: %s", host_id, err[:200]
        )
        return None
    reply = _extract_agy_print_text(outcome.stdout)
    if not reply:
        return None
    label = f"{cli_model}:{cli_effort}" if cli_effort else cli_model
    usage = _extract_agy_print_usage(
        outcome.stdout,
        prompt=prompt,
        reply=reply,
        cli_model=cli_model,
    )
    if telemetry_out is not None:
        telemetry_out.update(
            {
                "reply_full": reply,
                "raw_stdout": outcome.stdout,
                "duration_ms": outcome.duration_ms,
                "model_label": label,
                **usage,
            }
        )
    if read_only and _VERDICT_REJECT_RE.search(reply):
        return False, f"[agy --print {label}] {reply}"[:4000]
    return True, f"[agy --print {label}] {reply}"[:4000]


def _select_available_candidates(
    step: Mapping[str, Any],
    initial_candidate: Mapping[str, str],
    *,
    agents_by_harness: Mapping[str, str],
    configured_harnesses: Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
) -> list[tuple[dict[str, str], str]]:
    """Return ordered ``(candidate, agent_id)`` pairs ready on the target host."""
    agent_cfg = step.get("agent") or {}
    profile = _resolve_role_profile(agent_cfg, inputs or {})
    explicit_harness = agent_cfg.get("harness")
    candidates: list[dict[str, str]] = [dict(initial_candidate)]
    for fallback in ROLE_PROFILE_DEFAULTS.get(profile, ROLE_PROFILE_DEFAULTS["implement_deep"]):
        if fallback["harness"] != initial_candidate.get("harness"):
            candidates.append(dict(fallback))

    ready: list[tuple[dict[str, str], str]] = []
    registered: list[tuple[dict[str, str], str]] = []
    seen_harnesses: set[str] = set()
    for cand in candidates:
        harness = cand["harness"]
        if harness in seen_harnesses:
            continue
        if (
            harness == "codex-native"
            and _codex_in_7d_cooldown()
            and explicit_harness != "codex-native"
        ):
            continue
        if harness == "claude-native" and configured_harnesses:
            claude_state = configured_harnesses.get("claude-native")
            if (
                claude_state in ("needs-auth", "binary-missing", False)
                and explicit_harness != "claude-native"
            ):
                continue
        if harness == "antigravity-native" and configured_harnesses:
            agy_auth = configured_harnesses.get("antigravity")
            agy_cli = configured_harnesses.get("agy")
            if (
                agy_auth in ("needs-auth", "binary-missing", False)
                or agy_cli in ("needs-auth", "binary-missing", False)
            ) and explicit_harness != "antigravity-native":
                continue
        agent_id = agents_by_harness.get(harness)
        if not agent_id:
            continue
        seen_harnesses.add(harness)
        if not configured_harnesses or configured_harnesses.get(harness) is True:
            ready.append((cand, agent_id))
        else:
            registered.append((cand, agent_id))
    return ready or registered


def build_server_agent_step_fn(
    *,
    app_state: Any,
    conversation_store: ConversationStore,
    agent_store: Any,
    agent_cache: Any | None = None,
    permission_store: Any | None = None,
    host_registry: HostRegistry | None = None,
    runner_router: Any | None = None,
    file_store: Any | None = None,
    artifact_store: Any | None = None,
) -> AgentStepFn:
    """Build a server-wired ``agent_step_fn`` that runs each step in a nested OmniGent session."""

    async def _send_interrupt_best_effort(
        child_sid: str, conv: Any, runner_client: Any, user_id: str | None
    ) -> None:
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from omnigent.server.routes.sessions import _dispatch_session_event_to_runner

        with contextlib.suppress(Exception):
            await _dispatch_session_event_to_runner(
                child_sid,
                conv,
                SessionEventInput(type="interrupt"),
                conversation_store,
                runner_client,
                agent_name=None,
                file_store=file_store,
                artifact_store=artifact_store,
                created_by=user_id or RESERVED_USER_LOCAL,
                runner_router=runner_router,
            )

    async def _wait_for_child_turn(
        child_sid: str,
        *,
        stream: Any,
        timeout_s: float,
    ) -> tuple[bool, str | None]:
        from omnigent.server.routes._sessions.helpers import (
            _latest_assistant_text_from_store,
            _session_status_from_cache,
        )

        deadline = time.monotonic() + timeout_s
        started_at = time.monotonic()
        saw_active = False

        def _has_any_message() -> bool:
            page = conversation_store.list_items(child_sid, limit=5, type="message")
            return bool(getattr(page, "data", page))

        async def _check_store_terminal(
            *, allow_empty_reply: bool = False
        ) -> tuple[bool, bool, str | None]:
            conv = await asyncio.to_thread(conversation_store.get_conversation, child_sid)
            status = _session_status_from_cache(child_sid, conv.live_status if conv else None)
            if status == "running":
                return False, True, None
            if status == "failed":
                return True, False, "child session reported failed status"
            reply = await asyncio.to_thread(
                _latest_assistant_text_from_store,
                conversation_store,
                child_sid,
                stop_at_user_message=True,
            )
            if reply is not None:
                return True, True, None
            if allow_empty_reply and saw_active and (time.monotonic() - started_at) >= 10.0:
                return True, True, None
            return False, True, None

        try:
            async for event in stream:
                if time.monotonic() >= deadline:
                    return False, f"Agent step timed out after {int(timeout_s)}s"
                etype = str(event.get("type") or "")
                if etype in ("response.completed", "response.incomplete"):
                    done, ok, err = await _check_store_terminal(allow_empty_reply=False)
                    if done:
                        return ok, err
                    # Wait briefly if response.completed arrived before reply persistence.
                    await asyncio.sleep(0.25)
                    done, ok, err = await _check_store_terminal(allow_empty_reply=False)
                    if done:
                        return ok, err
                elif etype in ("response.failed", "error"):
                    err = event.get("error")
                    if isinstance(err, Mapping):
                        err = err.get("message") or str(err)
                    return False, str(err or f"child session emitted {etype}")
                elif etype == "session.status":
                    st = str(event.get("status") or "")
                    if st in ("running", "waiting"):
                        saw_active = True
                    elif st == "failed":
                        return False, str(event.get("error") or "child session failed")
                    elif st == "idle" and saw_active:
                        await asyncio.sleep(0.5)
                        done, ok, err = await _check_store_terminal(allow_empty_reply=True)
                        if done:
                            return ok, err
                elif etype == "session.heartbeat":
                    if (time.monotonic() - started_at) >= _BOOT_WATCHDOG_S:
                        has_msg = await asyncio.to_thread(_has_any_message)
                        if not has_msg:
                            return (
                                False,
                                f"child harness failed to start within {int(_BOOT_WATCHDOG_S)}s",
                            )
                    conv = await asyncio.to_thread(conversation_store.get_conversation, child_sid)
                    status = _session_status_from_cache(
                        child_sid, conv.live_status if conv else None
                    )
                    if status == "running":
                        saw_active = True
                    elif status == "failed":
                        return False, "child session reported failed status"
                    elif saw_active:
                        done, ok, err = await _check_store_terminal(allow_empty_reply=True)
                        if done:
                            return ok, err
        except SubscriberOverflowError:
            # Fall back to bounded polling when a high-volume stream overflows the mailbox.
            while time.monotonic() < deadline:
                if (time.monotonic() - started_at) >= _BOOT_WATCHDOG_S:
                    has_msg = await asyncio.to_thread(_has_any_message)
                    if not has_msg:
                        return (
                            False,
                            f"child harness failed to start within {int(_BOOT_WATCHDOG_S)}s",
                        )
                conv = await asyncio.to_thread(conversation_store.get_conversation, child_sid)
                status = _session_status_from_cache(child_sid, conv.live_status if conv else None)
                if status == "running":
                    saw_active = True
                elif status == "failed":
                    return False, "child session reported failed status"
                elif saw_active:
                    done, ok, err = await _check_store_terminal(allow_empty_reply=True)
                    if done:
                        return ok, err
                await asyncio.sleep(1.5)
            return False, f"Agent step timed out after {int(timeout_s)}s"

        done, ok, err = await _check_store_terminal(allow_empty_reply=True)
        if done:
            return ok, err
        return True, None

    async def _server_agent_step(
        ctx: _RunContext,
        step: Mapping[str, Any],
        candidate: Mapping[str, str],
        feedback: str,
    ) -> tuple[bool, str, str | None]:
        from omnigent.server.auth import LEVEL_OWNER, RESERVED_USER_LOCAL
        from omnigent.server.routes._sessions.helpers import (
            _latest_assistant_text_from_store,
            _session_status_from_cache,
        )
        from omnigent.server.routes.sessions import (
            _dispatch_session_event_to_runner,
            _ensure_runner_session_initialized,
            ensure_runner_connected,
        )

        step_id = str(step["id"])
        attempt = ctx.attempts.get(step_id, 1)
        agent_cfg = dict(step.get("agent") or {})
        read_only = bool(agent_cfg.get("read_only"))
        timeout_s = float(agent_cfg.get("timeout_s") or _DEFAULT_AGENT_STEP_TIMEOUT_S)
        protected_paths = list(agent_cfg.get("protected_paths") or ())

        target_host_id, configured_harnesses = _resolve_target_host_id(
            host_registry, ctx, agent_cfg.get("host")
        )
        if not target_host_id:
            return False, "No online host available for nested workflow agent step", None
        workspace = _render_template(str(agent_cfg.get("cwd") or ctx.workspace), ctx.inputs)
        if not workspace.strip() or "${inputs." in workspace or "{{inputs." in workspace:
            workspace = ctx.workspace

        agents_by_harness = await asyncio.to_thread(
            _list_agents_by_harness, agent_store, agent_cache
        )
        available = _select_available_candidates(
            step,
            candidate,
            agents_by_harness=agents_by_harness,
            configured_harnesses=configured_harnesses,
            inputs=ctx.inputs,
        )
        if not available:
            return (
                False,
                f"No registered agent available for harness {candidate.get('harness')!r}",
                None,
            )

        owner = ctx.user_id or RESERVED_USER_LOCAL
        prompt = _build_agent_step_prompt(
            ctx,
            step,
            feedback=feedback,
            read_only=read_only,
            protected_paths=protected_paths,
        )
        event_input = SessionEventInput(
            type="message",
            data={
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        )
        wf_runner = getattr(app_state, "workflow_runner", None)

        last_err = f"No registered agent available for harness {candidate.get('harness')!r}"
        primary_err: str | None = None
        last_child_sid: str | None = None

        async def _stop_child_runner_best_effort(sid: str, conv_obj: Any) -> None:
            if (
                conv_obj is None
                or host_registry is None
                or not getattr(conv_obj, "host_id", None)
                or not getattr(conv_obj, "runner_id", None)
            ):
                return
            with contextlib.suppress(Exception):
                from omnigent.server.routes._sessions.orchestration import (
                    _stop_host_runner_intentionally,
                )

                await _stop_host_runner_intentionally(
                    sid,
                    conv_obj.host_id,
                    conv_obj.runner_id,
                    host_registry,
                    conversation_store,
                )

        for idx, (selected, agent_id) in enumerate(available):
            harness = selected["harness"]
            if harness == "antigravity-native":
                agy_child_sid = uuid.uuid4().hex
                agy_labels = {
                    "omnigent.created_by_session_id": ctx.session_id,
                    "omnigent.workflow_id": ctx.workflow_id,
                    "omnigent.workflow_step": step_id,
                    "omnigent.workflow_attempt": str(attempt),
                    "omnigent.headless_agy": "true",
                }
                agy_created = False
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        conversation_store.create_conversation,
                        conversation_id=agy_child_sid,
                        agent_id=agent_id,
                        title=f"{step.get('name') or step_id} (attempt {attempt})",
                        host_id=target_host_id,
                        workspace=workspace,
                        labels=agy_labels,
                        model_override=selected["model"],
                    )
                    agy_created = True
                    from omnigent.entities.conversation import NewConversationItem

                    await asyncio.to_thread(
                        conversation_store.append,
                        agy_child_sid,
                        [
                            NewConversationItem(
                                type="message",
                                data={
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": prompt}],
                                },
                            )
                        ],
                    )
                agy_telemetry: dict[str, Any] = {}
                headless_res = await _run_headless_agy_fallback(
                    host_registry=host_registry,
                    host_id=target_host_id,
                    cwd=workspace,
                    selected=selected,
                    prompt=prompt,
                    read_only=read_only,
                    timeout_s=timeout_s,
                    user_id=ctx.user_id,
                    main_workspace=ctx.workspace,
                    telemetry_out=agy_telemetry,
                )
                if headless_res is not None:
                    h_ok, h_summary = headless_res
                    cand_meta: dict[str, Any] = dict(selected)
                    for mkey in (
                        "input_tokens",
                        "output_tokens",
                        "total_tokens",
                        "api_equivalent_usd",
                    ):
                        if mkey in agy_telemetry:
                            cand_meta[mkey] = agy_telemetry[mkey]
                    ctx.last_agent_candidate[step_id] = cand_meta
                    full_reply = str(agy_telemetry.get("reply_full") or h_summary)
                    if agy_created:
                        with contextlib.suppress(Exception):
                            from omnigent.entities.conversation import NewConversationItem

                            await asyncio.to_thread(
                                conversation_store.append,
                                agy_child_sid,
                                [
                                    NewConversationItem(
                                        type="message",
                                        data={
                                            "role": "assistant",
                                            "agent": str(selected["model"]),
                                            "content": [
                                                {"type": "output_text", "text": full_reply}
                                            ],
                                        },
                                    )
                                ],
                            )
                            in_t = int(agy_telemetry.get("input_tokens") or 0)
                            out_t = int(agy_telemetry.get("output_tokens") or 0)
                            tot_t = int(agy_telemetry.get("total_tokens") or (in_t + out_t))
                            api_u = float(agy_telemetry.get("api_equivalent_usd") or 0.0)
                            mdl_key = str(selected["model"])
                            await asyncio.to_thread(
                                conversation_store.set_session_usage,
                                agy_child_sid,
                                {
                                    "input_tokens": in_t,
                                    "output_tokens": out_t,
                                    "total_tokens": tot_t,
                                    "api_equivalent_usd": api_u,
                                    "by_model": {
                                        mdl_key: {
                                            "input_tokens": in_t,
                                            "output_tokens": out_t,
                                            "total_tokens": tot_t,
                                            "api_equivalent_usd": api_u,
                                        }
                                    },
                                },
                            )
                    factory_rid = str(ctx.inputs.get("factory_run_id") or "").strip()
                    if factory_rid and "{{" not in factory_rid and "${" not in factory_rid:
                        run_art = (
                            Path.home()
                            / ".local"
                            / "share"
                            / "omnigent-factory"
                            / "runs"
                            / factory_rid
                            / "artifacts"
                        )
                        if run_art.parent.is_dir():
                            with contextlib.suppress(OSError):
                                run_art.mkdir(parents=True, exist_ok=True)
                                (run_art / f"cross_review_attempt_{attempt}.log").write_text(
                                    full_reply + "\n", encoding="utf-8"
                                )
                                (run_art / f"cross_review_attempt_{attempt}.json").write_text(
                                    json.dumps(
                                        {
                                            "step": step_id,
                                            "attempt": attempt,
                                            "session_id": agy_child_sid if agy_created else None,
                                            "harness": "agy-headless",
                                            "model": agy_telemetry.get("model_label")
                                            or selected["model"],
                                            "vendor": "gemini",
                                            "status": "done" if h_ok else "failed",
                                            "duration_s": round(
                                                float(agy_telemetry.get("duration_ms") or 0.0)
                                                / 1000.0,
                                                2,
                                            ),
                                            "tokens": int(agy_telemetry.get("total_tokens") or 0),
                                            "cost_usd": float(
                                                agy_telemetry.get("api_equivalent_usd") or 0.0
                                            ),
                                            "summary": full_reply[:8000],
                                        },
                                        indent=2,
                                    )
                                    + "\n",
                                    encoding="utf-8",
                                )
                    return h_ok, h_summary, (agy_child_sid if agy_created else None)
                if agy_created:
                    with contextlib.suppress(Exception):
                        await conversation_store.delete_conversation(
                            agy_child_sid, run_delete_hooks=False
                        )
                agy_err = f"Headless agy execution unavailable for {selected['model']}"
                last_err = primary_err or agy_err
                if idx + 1 < len(available):
                    _logger.warning(
                        "WorkflowRunner: %s (%s); failing over to next ladder candidate",
                        agy_err,
                        harness,
                    )
                    continue
                ctx.last_agent_candidate[step_id] = dict(selected)
                return False, last_err, last_child_sid

            disconnect_retries = 0
            while True:
                child_sid = uuid.uuid4().hex
                last_child_sid = child_sid
                launch_args = _launch_args_for_agent_step(harness, read_only=read_only)
                labels = {
                    "omnigent.created_by_session_id": ctx.session_id,
                    "omnigent.workflow_id": ctx.workflow_id,
                    "omnigent.workflow_step": step_id,
                    "omnigent.workflow_attempt": str(attempt),
                }
                conv = await asyncio.to_thread(
                    conversation_store.create_conversation,
                    conversation_id=child_sid,
                    agent_id=agent_id,
                    title=f"{step.get('name') or step_id} (attempt {attempt})",
                    host_id=target_host_id,
                    workspace=workspace,
                    terminal_launch_args=launch_args,
                    labels=labels,
                )
                updated = await asyncio.to_thread(
                    conversation_store.update_conversation,
                    child_sid,
                    model_override=selected["model"],
                    reasoning_effort=selected["effort"] if harness == "codex-native" else None,
                )
                if updated is not None:
                    conv = updated

                if permission_store is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(permission_store.ensure_user, owner)
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            permission_store.grant, owner, child_sid, LEVEL_OWNER
                        )

                runner_client, conv = await ensure_runner_connected(
                    session_id=child_sid,
                    conv=conv,
                    app_state=app_state,
                    conversation_store=conversation_store,
                    runner_router=runner_router,
                    unattended=True,
                )
                if runner_client is None:
                    last_err = (
                        f"Could not connect runner on host {target_host_id} for {child_sid[:8]}"
                    )
                    if primary_err is None:
                        primary_err = last_err
                    if idx + 1 < len(available):
                        _logger.warning(
                            "WorkflowRunner: %s (%s); failing over to next ladder candidate",
                            last_err,
                            harness,
                        )
                        break
                    ctx.last_agent_candidate[step_id] = dict(selected)
                    return False, last_err, child_sid

                await _ensure_runner_session_initialized(
                    child_sid, conv, runner_client, conversation_store
                )

                # Subscribe before dispatch so fast terminal events cannot race ahead.
                stream = session_stream.subscribe(
                    child_sid,
                    heartbeat_interval_s=2.0,
                    ready_event={"type": "_wf_subscribed"},
                )
                if wf_runner is not None and hasattr(wf_runner, "_active_child_sessions"):
                    wf_runner._active_child_sessions[ctx.session_id] = child_sid

                try:
                    await anext(stream)
                    dispatch_res = await _dispatch_session_event_to_runner(
                        child_sid,
                        conv,
                        event_input,
                        conversation_store,
                        runner_client,
                        agent_name=None,
                        file_store=file_store,
                        artifact_store=artifact_store,
                        created_by=owner,
                        runner_router=runner_router,
                    )
                    if not getattr(dispatch_res, "accepted", True):
                        last_err = f"Runner rejected workflow agent prompt for {child_sid[:8]}"
                        if primary_err is None:
                            primary_err = last_err
                        await _stop_child_runner_best_effort(child_sid, conv)
                        if idx + 1 < len(available):
                            break
                        ctx.last_agent_candidate[step_id] = dict(selected)
                        return False, last_err, child_sid

                    turn_ok, turn_err = await _wait_for_child_turn(
                        child_sid,
                        stream=stream,
                        timeout_s=timeout_s,
                    )
                    if not turn_ok:
                        await _send_interrupt_best_effort(
                            child_sid, conv, runner_client, ctx.user_id
                        )
                        last_err = turn_err or f"Child session {child_sid[:8]} failed"
                        if primary_err is None:
                            primary_err = last_err
                        latest_conv = await asyncio.to_thread(
                            conversation_store.get_conversation, child_sid
                        )
                        await _stop_child_runner_best_effort(child_sid, latest_conv or conv)
                        err_lower = last_err.lower()
                        if (
                            "runner_disconnected" in err_lower
                            or "runner disconnected unexpectedly" in err_lower
                        ) and disconnect_retries < 1:
                            disconnect_retries += 1
                            _logger.warning(
                                "WorkflowRunner: transient disconnect on %s (%s); retrying once",
                                child_sid[:8],
                                harness,
                            )
                            await asyncio.sleep(3.0)
                            continue
                        if (
                            "failed to start within" in last_err
                            or "response.failed" in err_lower
                            or "child session emitted error" in err_lower
                            or "rate limit" in err_lower
                            or "usage limit" in err_lower
                            or "quota" in err_lower
                            or "overloaded" in err_lower
                            or "capacity" in err_lower
                            or " 429" in err_lower
                        ) and idx + 1 < len(available):
                            _logger.warning(
                                "WorkflowRunner: %s (%s); failing over to next ladder candidate",
                                last_err,
                                harness,
                            )
                            break
                        ctx.last_agent_candidate[step_id] = dict(selected)
                        return False, last_err, child_sid
                except asyncio.CancelledError:
                    await _send_interrupt_best_effort(child_sid, conv, runner_client, ctx.user_id)
                    raise
                finally:
                    with contextlib.suppress(Exception):
                        await stream.aclose()
                    if wf_runner is not None and hasattr(wf_runner, "_active_child_sessions"):
                        wf_runner._active_child_sessions.pop(ctx.session_id, None)

                final_conv = await asyncio.to_thread(
                    conversation_store.get_conversation, child_sid
                )
                final_status = _session_status_from_cache(
                    child_sid, final_conv.live_status if final_conv else None
                )
                reply = await asyncio.to_thread(
                    _latest_assistant_text_from_store,
                    conversation_store,
                    child_sid,
                    stop_at_user_message=True,
                )
                await _stop_child_runner_best_effort(child_sid, final_conv or conv)
                ctx.last_agent_candidate[step_id] = dict(selected)
                if final_status == "failed":
                    err_summary = (reply or "session failed")[:300]
                    return (
                        False,
                        f"Child session {child_sid[:8]} failed: {err_summary}",
                        child_sid,
                    )
                if read_only and reply and _VERDICT_REJECT_RE.search(reply):
                    return False, reply[:1200], child_sid
                summary = (reply or f"Completed in child session {child_sid[:8]}").strip()
                return True, summary[:600], child_sid

        return False, last_err, last_child_sid

    return _server_agent_step
