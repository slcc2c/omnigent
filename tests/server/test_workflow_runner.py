"""Tests for the server-side deterministic WorkflowRunner."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from omnigent.entities.workflow_questions import workflow_elicitation_id
from omnigent.server.routes._host_exec import HostExecOutcome
from omnigent.server.workflow_runner import (
    WorkflowRunner,
    is_deterministic_workflow,
    resolve_role_candidate,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_journal_store import SessionJournalStore

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
WF_ID = "9a3c1e5b7d2f4a6c8e0b1d3f5a7c9e2b"
HOST_ID = "33333333333333333333333333333333"


@pytest.mark.asyncio
async def test_workflow_runner_executes_check_on_fail_rewind_and_gate(
    db_uri: str, tmp_path: Path
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)

    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Converge and ship",
            "source": "workflow",
            "steps": [
                {
                    "id": "implement",
                    "name": "Implement",
                    "agent": {"role_profile": "implement_deep"},
                },
                {
                    "id": "verify",
                    "name": "Verify",
                    "depends_on": ["implement"],
                    "kind": "check",
                    "check": {"commands": ["pytest -q"]},
                    "on_fail": {"goto": "implement", "max_attempts": 2},
                },
                {
                    "id": "approve",
                    "name": "Approve",
                    "depends_on": ["verify"],
                    "kind": "gate",
                    "gate": {
                        "questions": [
                            {
                                "header": "Ship",
                                "question": "Approve release?",
                                "options": [{"label": "Approve"}, {"label": "Reject"}],
                                "recommended": "Approve",
                            }
                        ]
                    },
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry
    assert is_deterministic_workflow(plan_entry.content["steps"])

    verify_calls = {"count": 0}
    agent_feedbacks: list[str] = []

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        verify_calls["count"] += 1
        if verify_calls["count"] == 1:
            return HostExecOutcome(
                status="failed",
                exit_code=1,
                stdout="",
                stderr="AssertionError: expected 2",
                duration_ms=25,
                error="command exited with status 1",
            )
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout="120 passed",
            stderr="",
            duration_ms=40,
        )

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, feedback: str
    ) -> tuple[bool, str, str | None]:
        agent_feedbacks.append(feedback)
        return True, "implemented fix", "child_1"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION,
        workflow_id=WF_ID,
        host_id="host-a",
        workspace=str(tmp_path),
    )

    # Wait until gate parks, then resolve it via server gate API.
    elicitation_id = workflow_elicitation_id(SESSION, f"wf:{SESSION}:approve:a1:gate")
    for _ in range(50):
        if runner.resolve_gate(
            elicitation_id, action="accept", content={"Approve release?": "Approve"}
        ):
            break
        await asyncio.sleep(0.02)
    await asyncio.wait_for(task, timeout=5.0)

    assert verify_calls["count"] == 2
    assert len(agent_feedbacks) == 2
    assert "Attempt 1 failed at step 'verify'" in agent_feedbacks[1]
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert {k: v.content["status"] for k, v in statuses.items()} == {
        "implement": "done",
        "verify": "done",
        "approve": "done",
    }


@pytest.mark.asyncio
async def test_workflow_runner_parks_deferred_display_and_resumes_on_wake(
    db_uri: str, tmp_path: Path
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "UI Sweep",
            "source": "workflow",
            "steps": [
                {
                    "id": "capture",
                    "name": "Capture UI",
                    "kind": "check",
                    "check": {"commands": ["capture"], "display_policy": "daytime_wake"},
                }
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    calls = {"n": 0}

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        calls["n"] += 1
        if calls["n"] == 1:
            return HostExecOutcome(
                status="deferred_display",
                exit_code=75,
                stdout="",
                stderr="",
                duration_ms=5,
                display_state="asleep",
            )
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout="captured 4 pngs",
            stderr="",
            duration_ms=50,
            display_state="awake",
        )

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
    )
    task = runner.start_run(
        session_id=SESSION,
        workflow_id=WF_ID,
        host_id="host-studio",
        workspace=str(tmp_path),
    )
    await asyncio.sleep(0.05)
    assert calls["n"] == 1 and not task.done()
    await runner.on_host_display_wake("host-studio", "awake")
    await asyncio.wait_for(task, timeout=5.0)
    assert calls["n"] == 2
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert statuses["capture"].content["status"] == "done"


def test_resolve_role_candidate_honors_85_bg_and_95_explicit_quotas() -> None:
    # At 88% Codex usage, background run steps over to Antigravity; explicit run still uses Codex.
    bg = resolve_role_candidate(
        {"role_profile": "implement_deep"},
        quota_pct_by_harness={"codex-native": 88.0, "antigravity-native": 20.0},
        is_background=True,
    )
    assert bg["harness"] == "antigravity-native"
    explicit = resolve_role_candidate(
        {"role_profile": "implement_deep"},
        quota_pct_by_harness={"codex-native": 88.0, "antigravity-native": 20.0},
        is_background=False,
    )
    assert explicit["harness"] == "codex-native"


@pytest.mark.asyncio
async def test_only_on_retry_skips_agent_on_happy_path(db_uri: str, tmp_path: Path) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Repair-only happy path",
            "source": "workflow",
            "steps": [
                {
                    "id": "repair",
                    "name": "Repair Defect",
                    "agent": {"role_profile": "implement_deep", "only_on_retry": True},
                },
                {
                    "id": "verify",
                    "name": "Verify",
                    "depends_on": ["repair"],
                    "kind": "check",
                    "check": {"commands": ["pytest -q"]},
                    "on_fail": {"goto": "repair", "max_attempts": 2},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    agent_calls: list[str] = []

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        return HostExecOutcome(status="ok", exit_code=0, stdout="ok", stderr="", duration_ms=10)

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, feedback: str
    ) -> tuple[bool, str, str | None]:
        agent_calls.append(feedback)
        return True, "fixed", "child_unused"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
    )
    await asyncio.wait_for(task, timeout=5.0)

    assert agent_calls == []
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert {k: v.content["status"] for k, v in statuses.items()} == {
        "repair": "done",
        "verify": "done",
    }
    assert "only_on_retry" in (statuses["repair"].content.get("text") or "")


@pytest.mark.asyncio
async def test_only_on_retry_runs_agent_with_stderr_on_check_rewind(
    db_uri: str, tmp_path: Path
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Self-heal on check failure",
            "source": "workflow",
            "steps": [
                {
                    "id": "repair",
                    "name": "Repair Defect",
                    "agent": {"role_profile": "implement_deep", "only_on_retry": True},
                },
                {
                    "id": "verify",
                    "name": "Verify",
                    "depends_on": ["repair"],
                    "kind": "check",
                    "check": {"commands": ["pytest -q"]},
                    "on_fail": {"goto": "repair", "max_attempts": 2},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    checks = {"n": 0}
    agent_feedbacks: list[str] = []

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        checks["n"] += 1
        if checks["n"] == 1:
            return HostExecOutcome(
                status="failed",
                exit_code=1,
                stdout="FAILED test_calc.py::test_add",
                stderr="AssertionError: -1 != 5",
                duration_ms=20,
                error="command exited with status 1",
            )
        return HostExecOutcome(
            status="ok", exit_code=0, stdout="1 passed", stderr="", duration_ms=15
        )

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, feedback: str
    ) -> tuple[bool, str, str | None]:
        agent_feedbacks.append(feedback)
        return True, "fixed calc.py", "child_repair_1"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
    )
    await asyncio.wait_for(task, timeout=5.0)

    assert checks["n"] == 2
    assert len(agent_feedbacks) == 1
    assert "AssertionError: -1 != 5" in agent_feedbacks[0]
    assert "FAILED test_calc.py::test_add" in agent_feedbacks[0]
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert {k: v.content["status"] for k, v in statuses.items()} == {
        "repair": "done",
        "verify": "done",
    }
    entries = journal.list_entries(SESSION).entries
    dispatch_results = [e for e in entries if e.kind == "dispatch_result" and e.step == "repair"]
    assert dispatch_results and dispatch_results[-1].content.get("session_id") == "child_repair_1"


@pytest.mark.asyncio
async def test_agent_step_rejects_protected_path_modification(db_uri: str, tmp_path: Path) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Protected path guard",
            "source": "workflow",
            "steps": [
                {
                    "id": "edit",
                    "name": "Edit Code",
                    "agent": {
                        "role_profile": "implement_light",
                        "protected_paths": ["secrets/", "config/prod.yaml"],
                    },
                }
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout=" M secrets/key.pem\n M app.py\n",
            stderr="",
            duration_ms=5,
        )

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        return True, "edited files", "child_edit_1"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
    )
    await asyncio.wait_for(task, timeout=5.0)

    [statuses] = journal.plan_step_statuses([plan_entry])
    assert statuses["edit"].content["status"] == "failed"
    assert "protected paths modified: secrets/key.pem" in (
        statuses["edit"].content.get("text") or ""
    )


@pytest.mark.asyncio
async def test_server_agent_step_spawns_linked_child_and_handles_verdict_rewind(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.runtime import session_stream
    from omnigent.server.workflow_runner import build_server_agent_step_fn

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Implement and review",
            "source": "workflow",
            "steps": [
                {
                    "id": "implement",
                    "name": "Implement Feature",
                    "goal": "Implement the requested change.",
                    "agent": {"role_profile": "implement_deep"},
                },
                {
                    "id": "review",
                    "name": "Cross Review",
                    "depends_on": ["implement"],
                    "goal": "Review the diff.",
                    "agent": {"role_profile": "cross_review_adversarial", "read_only": True},
                    "on_fail": {"goto": "implement", "max_attempts": 2},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    codex_agent_id = "11111111111111111111111111111111"
    agy_agent_id = "22222222222222222222222222222222"
    fake_agents = [
        SimpleNamespace(id=codex_agent_id, harness="codex-native"),
        SimpleNamespace(id=agy_agent_id, harness="antigravity-native"),
    ]
    fake_agent_store = SimpleNamespace(
        list=lambda **_kw: SimpleNamespace(data=fake_agents, has_more=False)
    )
    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID,
        hello=SimpleNamespace(
            name="workstation-a",
            configured_harnesses={"codex-native": True, "antigravity-native": True},
        ),
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    app_state = SimpleNamespace(workflow_runner=None)

    dispatched: list[tuple[str, str]] = []
    bg_tasks: list[asyncio.Task[None]] = []
    review_attempts = {"n": 0}

    async def fake_ensure_connected(**kwargs: Any) -> tuple[Any, Any]:
        return object(), kwargs["conv"]

    async def fake_ensure_init(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_dispatch(
        child_sid: str, _conv: Any, event_input: Any, conv_store: Any, *_args: Any, **_kwargs: Any
    ) -> Any:
        prompt_text = event_input.data["content"][0]["text"]
        dispatched.append((child_sid, prompt_text))
        child_conv = conv_store.get_conversation(child_sid)
        step = (child_conv.labels or {}).get("omnigent.workflow_step")
        if step == "review":
            review_attempts["n"] += 1
            reply = (
                "Found a bug.\nVERDICT: REJECT"
                if review_attempts["n"] == 1
                else "Looks clean.\nVERDICT: APPROVE"
            )
        else:
            reply = "Implemented and verified."

        async def _complete_turn() -> None:
            await asyncio.sleep(0.01)
            conv_store.append(
                child_sid,
                [
                    NewConversationItem(
                        type="message",
                        response_id="resp_1",
                        data=MessageData(
                            role="assistant",
                            agent="worker",
                            content=[{"type": "output_text", "text": reply}],
                        ),
                    )
                ],
            )
            session_stream.publish(child_sid, {"type": "response.completed"})

        bg_tasks.append(asyncio.create_task(_complete_turn()))
        return SimpleNamespace(accepted=True)

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.ensure_runner_connected", fake_ensure_connected
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._ensure_runner_session_initialized", fake_ensure_init
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._dispatch_session_event_to_runner", fake_dispatch
    )

    agent_fn = build_server_agent_step_fn(
        app_state=app_state,
        conversation_store=conversations,
        agent_store=fake_agent_store,
        host_registry=fake_host_registry,  # type: ignore[arg-type]
    )
    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        host_registry=fake_host_registry,  # type: ignore[arg-type]
        agent_step_fn=agent_fn,
    )
    app_state.workflow_runner = runner

    task = runner.start_run(
        session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
    )
    await asyncio.wait_for(task, timeout=5.0)

    # implement(a1) -> review(a1, REJECT) -> implement(a2, feedback) -> review(a2, APPROVE)
    assert len(dispatched) == 4
    assert "VERDICT: REJECT" in dispatched[2][1]
    child0 = conversations.get_conversation(dispatched[0][0])
    assert child0 is not None
    assert child0.labels.get("omnigent.created_by_session_id") == SESSION
    assert child0.labels.get("omnigent.workflow_id") == WF_ID
    assert child0.agent_id == codex_agent_id
    assert child0.model_override == "gpt-6.3-astra"
    child1 = conversations.get_conversation(dispatched[1][0])
    assert child1 is not None
    assert child1.agent_id == agy_agent_id
    assert child1.model_override == "gemini-4-neon-high"

    [statuses] = journal.plan_step_statuses([plan_entry])
    assert {k: v.content["status"] for k, v in statuses.items()} == {
        "implement": "done",
        "review": "done",
    }
    await runner.shutdown()


@pytest.mark.asyncio
async def test_exit_77_skips_on_fail_llm_repair(db_uri: str, tmp_path: Path) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Permission gated check",
            "source": "workflow",
            "steps": [
                {
                    "id": "repair",
                    "name": "Repair Defect",
                    "agent": {"role_profile": "implement_deep", "only_on_retry": True},
                },
                {
                    "id": "capture",
                    "name": "Live UI Audit",
                    "depends_on": ["repair"],
                    "kind": "check",
                    "check": {"commands": ["verify.sh"]},
                    "on_fail": {"goto": "repair", "max_attempts": 2},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    agent_calls: list[str] = []

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        return HostExecOutcome(
            status="failed",
            exit_code=77,
            stdout="",
            stderr="Accessibility permission denied",
            duration_ms=12,
            error="command exited with status 77",
        )

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, feedback: str
    ) -> tuple[bool, str, str | None]:
        agent_calls.append(feedback)
        return True, "should not run", "child_unused"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
    )
    await asyncio.wait_for(task, timeout=5.0)

    assert agent_calls == []
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert statuses["capture"].content["status"] == "failed"
    notes = [
        e.content.get("body", "")
        for e in journal.list_entries(SESSION).entries
        if e.kind == "note"
    ]
    assert any("exit 77" in body for body in notes)


@pytest.mark.asyncio
async def test_antigravity_cold_start_uses_headless_agy_fallback_before_codex(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server import workflow_runner as wr

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Cross-vendor review fallback",
            "source": "workflow",
            "steps": [
                {
                    "id": "review",
                    "name": "Cross Review",
                    "goal": "Review diff.",
                    "agent": {"role_profile": "cross_review_adversarial", "read_only": True},
                }
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    ).entry

    codex_id = "11111111111111111111111111111111"
    agy_id = "22222222222222222222222222222222"
    fake_agents = [
        SimpleNamespace(id=codex_id, harness="codex-native"),
        SimpleNamespace(id=agy_id, harness="antigravity-native"),
    ]
    fake_agent_store = SimpleNamespace(
        list=lambda **_kw: SimpleNamespace(data=fake_agents, has_more=False)
    )
    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID,
        hello=SimpleNamespace(
            name="workstation-a",
            configured_harnesses={"codex-native": True, "antigravity-native": True},
        ),
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    app_state = SimpleNamespace(workflow_runner=None)

    spawned_agents: list[str] = []
    exec_commands_seen: list[str] = []

    async def fake_ensure_connected(**kwargs: Any) -> tuple[Any, Any]:
        spawned_agents.append(kwargs["conv"].agent_id)
        return object(), kwargs["conv"]

    async def fake_ensure_init(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_dispatch(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(accepted=True)

    async def fake_exec_on_host(
        _registry: Any, _host_id: str, *, commands: Any, **_kwargs: Any
    ) -> HostExecOutcome:
        exec_commands_seen.extend(commands)
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout='{"result": "Diff looks clean.\\nVERDICT: APPROVE"}',
            stderr="",
            duration_ms=120,
        )

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.ensure_runner_connected", fake_ensure_connected
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._ensure_runner_session_initialized", fake_ensure_init
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._dispatch_session_event_to_runner", fake_dispatch
    )
    monkeypatch.setattr(wr, "exec_command_on_host", fake_exec_on_host)

    # Simulate immediate 30s cold-start timeout on the first heartbeat.
    orig_subscribe = wr.session_stream.subscribe

    async def fake_subscribe(_sid: str, **_kwargs: Any) -> Any:
        yield {"type": "_wf_subscribed"}
        yield {"type": "session.heartbeat"}

    monkeypatch.setattr(wr.session_stream, "subscribe", fake_subscribe)
    monkeypatch.setattr(wr, "_BOOT_WATCHDOG_S", 0.0)
    try:
        agent_fn = wr.build_server_agent_step_fn(
            app_state=app_state,
            conversation_store=conversations,
            agent_store=fake_agent_store,
            host_registry=fake_host_registry,  # type: ignore[arg-type]
        )
        runner = WorkflowRunner(
            conversation_store=conversations,
            journal_store=journal,
            host_registry=fake_host_registry,  # type: ignore[arg-type]
            agent_step_fn=agent_fn,
        )
        app_state.workflow_runner = runner
        task = runner.start_run(
            session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
        )
        await asyncio.wait_for(task, timeout=5.0)
    finally:
        monkeypatch.setattr(wr.session_stream, "subscribe", orig_subscribe)

    # Never fell over to Codex; ran headless agy --print --no-server with gemini-4-neon.
    assert spawned_agents == [agy_id]
    assert exec_commands_seen and "--no-server" in exec_commands_seen[0]
    assert "gemini-4-neon" in exec_commands_seen[0]
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert statuses["review"].content["status"] == "done"
    assert "agy --print gemini-4-neon:high" in (statuses["review"].content.get("text") or "")


def test_normalize_plan_preserves_explicit_agent_kind_only() -> None:
    from omnigent.entities.session_journal import normalize_plan

    plan = normalize_plan(
        [
            {"id": "legacy", "name": "Legacy prompt step"},
            {"id": "explicit", "name": "Explicit agent", "kind": "agent"},
            {
                "id": "configured",
                "name": "Configured agent",
                "agent": {"role_profile": "implement_light"},
            },
        ],
        name="Kind preservation test",
    )
    by_id = {s["id"]: s for s in plan["steps"]}
    assert "kind" not in by_id["legacy"]
    assert by_id["explicit"]["kind"] == "agent"
    assert by_id["configured"]["kind"] == "agent"


@pytest.mark.asyncio
async def test_on_complete_and_worktree_create_export(db_uri: str, tmp_path: Path) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Worktree and completion callback",
            "source": "workflow",
            "steps": [
                {
                    "id": "impl",
                    "name": "Implement",
                    "kind": "agent",
                    "agent": {"role_profile": "implement_light", "worktree": "create"},
                },
                {
                    "id": "verify",
                    "name": "Verify",
                    "depends_on": ["impl"],
                    "kind": "check",
                    "check": {"commands": ["echo ${inputs.worktree}"]},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    )

    seen_cmds: list[str] = []
    seen_agent_cwd: list[str] = []
    callbacks: list[tuple[str, str, str | None]] = []

    async def fake_exec(**kwargs: Any) -> HostExecOutcome:
        cmds = list(kwargs.get("commands") or [])
        seen_cmds.extend(cmds)
        return HostExecOutcome(status="ok", exit_code=0, stdout="ok\n", stderr="", duration_ms=5)

    async def fake_agent(
        _ctx: Any, step: Any, _cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        seen_agent_cwd.append(str((step.get("agent") or {}).get("cwd") or ""))
        return True, "done", "child_wt_1"

    async def on_done(status: str, summary: str, error: str | None) -> None:
        callbacks.append((status, summary, error))

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    task = runner.start_run(
        session_id=SESSION,
        workflow_id=WF_ID,
        host_id=HOST_ID,
        workspace=str(tmp_path),
        on_complete=on_done,
    )
    await asyncio.wait_for(task, timeout=5.0)

    expected_wt = f"/tmp/omnigent-wt-{SESSION[:8]}-impl"
    assert any("worktree add --detach" in cmd and expected_wt in cmd for cmd in seen_cmds)
    assert seen_agent_cwd == [expected_wt]
    assert any(cmd == f"echo {expected_wt}" for cmd in seen_cmds)
    assert callbacks and callbacks[0][0] == "succeeded"
    assert callbacks[0][2] is None

