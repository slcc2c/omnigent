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
async def test_agent_step_ignores_preexisting_dirty_protected_path(
    db_uri: str, tmp_path: Path
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Pre-existing dirty protected path",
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

    snapshots = [
        "#PROTECTED_SNAPSHOT_V1\n M\taaa111\tsecrets/key.pem\n",
        "#PROTECTED_SNAPSHOT_V1\n M\taaa111\tsecrets/key.pem\n M\tbbb222\tapp.py\n",
    ]
    call_idx = {"n": 0}

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        out = snapshots[min(call_idx["n"], len(snapshots) - 1)]
        call_idx["n"] += 1
        return HostExecOutcome(status="ok", exit_code=0, stdout=out, stderr="", duration_ms=5)

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        return True, "edited app.py only", "child_edit_clean"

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
    assert statuses["edit"].content["status"] == "done"


@pytest.mark.asyncio
async def test_agent_step_rejects_newly_modified_protected_path(
    db_uri: str, tmp_path: Path
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    plan_entry = journal.append(
        SESSION,
        "plan",
        {
            "name": "Newly modified protected path",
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

    snapshots = [
        "#PROTECTED_SNAPSHOT_V1\n M\taaa111\tsecrets/key.pem\n",
        "#PROTECTED_SNAPSHOT_V1\n M\tccc333\tsecrets/key.pem\n M\tddd444\tconfig/prod.yaml\n",
    ]
    call_idx = {"n": 0}

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        out = snapshots[min(call_idx["n"], len(snapshots) - 1)]
        call_idx["n"] += 1
        return HostExecOutcome(status="ok", exit_code=0, stdout=out, stderr="", duration_ms=5)

    async def fake_agent(
        _ctx: Any, _step: Any, _cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        return True, "edited protected files", "child_edit_dirty"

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
    text = statuses["edit"].content.get("text") or ""
    assert "config/prod.yaml" in text
    assert "secrets/key.pem" in text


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

    import json

    async def fake_exec_on_host(
        _registry: Any, _host_id: str, **_kwargs: Any
    ) -> HostExecOutcome:
        review_attempts["n"] += 1
        reply = (
            "Found a bug.\nVERDICT: REJECT"
            if review_attempts["n"] == 1
            else "Looks clean.\nVERDICT: APPROVE"
        )
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout=json.dumps({"result": reply}),
            stderr="",
            duration_ms=25,
        )

    from omnigent.server import workflow_runner as wr

    monkeypatch.setattr(wr, "exec_command_on_host", fake_exec_on_host)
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
    assert len(dispatched) == 2
    assert review_attempts["n"] == 2
    assert "VERDICT: REJECT" in dispatched[1][1]
    child0 = conversations.get_conversation(dispatched[0][0])
    assert child0 is not None
    assert child0.labels.get("omnigent.created_by_session_id") == SESSION
    assert child0.labels.get("omnigent.workflow_id") == WF_ID
    assert child0.agent_id == codex_agent_id
    assert child0.model_override == "gpt-6.3-astra"
    review_results = [
        e
        for e in journal.list_entries(SESSION).entries
        if e.kind == "dispatch_result" and e.step == "review"
    ]
    assert review_results[-1].content["metrics"]["harness"] == "antigravity-native"
    assert review_results[-1].content["metrics"]["model"] == "gemini-4-carbon-high"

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

    # Never spawned a PTY TUI or fell over to Codex; ran headless agy --print directly.
    assert spawned_agents == []
    assert exec_commands_seen and "--no-server" in exec_commands_seen[0]
    assert "--print --no-server" not in exec_commands_seen[0]
    assert '--print="$PROMPT"' in exec_commands_seen[0]
    assert exec_commands_seen[0].index("--no-server") < exec_commands_seen[0].index(
        '--print="$PROMPT"'
    )
    assert "gemini-4-carbon" in exec_commands_seen[0]
    [statuses] = journal.plan_step_statuses([plan_entry])
    assert statuses["review"].content["status"] == "done"
    assert "agy --print gemini-4-carbon:high" in (statuses["review"].content.get("text") or "")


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
async def test_on_complete_and_worktree_create_export(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes import _host_worktree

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

    wt_path = str(tmp_path.parent / f"{tmp_path.name}-worktrees" / f"wf-{SESSION[:12]}")
    created_calls: list[dict[str, Any]] = []
    removed_calls: list[dict[str, Any]] = []
    seen_cmds: list[str] = []
    seen_agent_cwd: list[str] = []
    callbacks: list[tuple[str, str, str | None]] = []

    async def fake_create_wt(**kwargs: Any) -> Any:
        created_calls.append(kwargs)
        return _host_worktree.CreatedWorktree(
            worktree_path=wt_path,
            branch=kwargs["branch_name"],
            workspace=wt_path,
        )

    async def fake_remove_wt(**kwargs: Any) -> None:
        removed_calls.append(kwargs)

    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID, hello=SimpleNamespace(name="host-a", configured_harnesses={})
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    monkeypatch.setattr(_host_worktree, "create_worktree_on_host", fake_create_wt)
    monkeypatch.setattr(_host_worktree, "remove_worktree_on_host", fake_remove_wt)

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
        host_registry=fake_host_registry,  # type: ignore[arg-type]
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

    assert len(created_calls) == 1
    assert created_calls[0]["branch_name"] == f"wf/{SESSION[:12]}"
    assert not any("worktree add" in cmd for cmd in seen_cmds)
    assert seen_agent_cwd == [wt_path]
    assert any(cmd == f"echo {wt_path}" for cmd in seen_cmds)
    assert len(removed_calls) == 1
    assert removed_calls[0]["worktree_path"] == wt_path
    assert removed_calls[0]["delete_branch"] is True
    assert callbacks and callbacks[0][0] == "succeeded"
    assert callbacks[0][2] is None


@pytest.mark.asyncio
async def test_worktree_reuse_and_check_cwd_propagation(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes import _host_worktree

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Worktree reuse and check cwd",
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
                    "check": {"commands": ["pytest -q"], "cwd": "${inputs.worktree}"},
                },
                {
                    "id": "review",
                    "name": "Review",
                    "depends_on": ["verify"],
                    "kind": "agent",
                    "agent": {
                        "role_profile": "cross_review_adversarial",
                        "read_only": True,
                        "worktree": "reuse",
                    },
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan",
    )

    expected_wt = str(tmp_path.parent / f"{tmp_path.name}-worktrees" / "factory-issue-1")
    removed_calls: list[dict[str, Any]] = []

    async def fake_create_wt(**kwargs: Any) -> Any:
        return _host_worktree.CreatedWorktree(
            worktree_path=expected_wt,
            branch=kwargs["branch_name"],
            workspace=expected_wt,
        )

    async def fake_remove_wt(**kwargs: Any) -> None:
        removed_calls.append(kwargs)

    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID, hello=SimpleNamespace(name="host-a", configured_harnesses={})
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    monkeypatch.setattr(_host_worktree, "create_worktree_on_host", fake_create_wt)
    monkeypatch.setattr(_host_worktree, "remove_worktree_on_host", fake_remove_wt)

    check_cwds: list[str] = []
    agent_cwds: list[tuple[str, str]] = []

    async def fake_exec(**kwargs: Any) -> HostExecOutcome:
        cmds = list(kwargs.get("commands") or [])
        if cmds == ["pytest -q"]:
            check_cwds.append(str(kwargs.get("cwd") or ""))
        return HostExecOutcome(status="ok", exit_code=0, stdout="ok\n", stderr="", duration_ms=5)

    async def fake_agent(
        _ctx: Any, step: Any, _cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        agent_cwds.append((str(step["id"]), str((step.get("agent") or {}).get("cwd") or "")))
        return True, "done", f"child_{step['id']}"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        host_registry=fake_host_registry,  # type: ignore[arg-type]
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    await asyncio.wait_for(
        runner.start_run(
            session_id=SESSION,
            workflow_id=WF_ID,
            host_id=HOST_ID,
            workspace=str(tmp_path),
            inputs={"target_branch": "factory/issue-1"},
        ),
        timeout=5.0,
    )

    assert check_cwds == [expected_wt]
    assert agent_cwds == [("impl", expected_wt), ("review", expected_wt)]
    assert len(removed_calls) == 1
    assert removed_calls[0]["branch"] == f"factory/issue-1-{SESSION[:6]}"
    wt_notes = [
        e
        for e in journal.list_entries(SESSION).entries
        if e.kind == "note" and expected_wt in e.content.get("body", "")
    ]
    assert len(wt_notes) == 1

    # Unresolved ${inputs.worktree} on a check step falls back cleanly to workspace.
    fallback_sid = "5f92b5a0c0ee6db3f874f9c4a3f855a6"
    conversations.create_conversation(conversation_id=fallback_sid)
    journal.append(
        fallback_sid,
        "plan",
        {
            "name": "Fallback check cwd",
            "source": "workflow",
            "steps": [
                {
                    "id": "only-check",
                    "name": "Check",
                    "kind": "check",
                    "check": {"commands": ["pytest -q"], "cwd": "${inputs.worktree}"},
                }
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan:fb",
    )
    check_cwds.clear()
    await asyncio.wait_for(
        runner.start_run(
            session_id=fallback_sid,
            workflow_id=WF_ID,
            host_id=HOST_ID,
            workspace=str(tmp_path),
        ),
        timeout=5.0,
    )
    assert check_cwds == [str(tmp_path)]


@pytest.mark.asyncio
async def test_agent_failover_records_actual_candidate_metrics(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.entities import MessageData, NewConversationItem
    from omnigent.server import workflow_runner as wr

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Failover metrics",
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
    )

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

    async def fake_ensure_connected(**kwargs: Any) -> tuple[Any, Any]:
        return object(), kwargs["conv"]

    async def fake_ensure_init(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def fake_dispatch(
        child_sid: str, conv: Any, *_args: Any, **_kwargs: Any
    ) -> Any:
        if conv.agent_id == codex_id:
            conversations.append(
                child_sid,
                [
                    NewConversationItem(
                        type="message",
                        response_id="resp_ok",
                        data=MessageData(
                            role="assistant",
                            agent="worker",
                            content=[{"type": "output_text", "text": "VERDICT: APPROVE"}],
                        ),
                    )
                ],
            )
        return SimpleNamespace(accepted=True)

    async def fake_headless_none(**_kwargs: Any) -> None:
        return None

    async def fake_subscribe(sid: str, **_kwargs: Any) -> Any:
        conv = conversations.get_conversation(sid)
        yield {"type": "_wf_subscribed"}
        if conv is not None and conv.agent_id == agy_id:
            yield {"type": "session.heartbeat"}
        else:
            yield {"type": "response.completed"}

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.ensure_runner_connected", fake_ensure_connected
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._ensure_runner_session_initialized", fake_ensure_init
    )
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._dispatch_session_event_to_runner", fake_dispatch
    )
    monkeypatch.setattr(wr, "_run_headless_agy_fallback", fake_headless_none)
    monkeypatch.setattr(wr.session_stream, "subscribe", fake_subscribe)
    monkeypatch.setattr(wr, "_BOOT_WATCHDOG_S", 0.0)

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
    await asyncio.wait_for(
        runner.start_run(
            session_id=SESSION, workflow_id=WF_ID, host_id=HOST_ID, workspace=str(tmp_path)
        ),
        timeout=5.0,
    )

    entries = journal.list_entries(SESSION).entries
    results = [e for e in entries if e.kind == "dispatch_result" and e.step == "review"]
    notes = [e for e in entries if e.kind == "note" and e.step == "review"]
    assert results and results[-1].content["metrics"]["harness"] == "codex-native"
    assert results[-1].content["metrics"]["model"] == "gpt-6.3-astra"
    assert notes and "codex-native:gpt-6.3-astra" in notes[-1].content["body"]
    await runner.shutdown()


@pytest.mark.asyncio
async def test_worktree_retained_on_failure_and_role_profile_template(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.routes import _host_worktree

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Role profile template and failure retention",
            "source": "workflow",
            "steps": [
                {
                    "id": "impl",
                    "name": "Implement",
                    "kind": "agent",
                    "agent": {
                        "role_profile": "${inputs.implement_profile}",
                        "worktree": "create",
                    },
                },
                {
                    "id": "verify",
                    "name": "Verify",
                    "depends_on": ["impl"],
                    "kind": "check",
                    "check": {"commands": ["false"], "cwd": "${inputs.worktree}"},
                },
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan:fail",
    )

    wt_path = str(tmp_path.parent / f"{tmp_path.name}-worktrees" / "retain")
    removed_calls: list[dict[str, Any]] = []
    seen_candidates: list[dict[str, str]] = []

    async def fake_create_wt(**kwargs: Any) -> Any:
        return _host_worktree.CreatedWorktree(
            worktree_path=wt_path, branch=kwargs["branch_name"], workspace=wt_path
        )

    async def fake_remove_wt(**kwargs: Any) -> None:
        removed_calls.append(kwargs)

    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID, hello=SimpleNamespace(name="host-a", configured_harnesses={})
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    monkeypatch.setattr(_host_worktree, "create_worktree_on_host", fake_create_wt)
    monkeypatch.setattr(_host_worktree, "remove_worktree_on_host", fake_remove_wt)

    async def fake_exec(**_kwargs: Any) -> HostExecOutcome:
        return HostExecOutcome(
            status="failed", exit_code=1, stdout="", stderr="boom", duration_ms=5
        )

    async def fake_agent(
        _ctx: Any, _step: Any, cand: Any, _feedback: str
    ) -> tuple[bool, str, str | None]:
        seen_candidates.append(dict(cand))
        return True, "done", "child_1"

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        host_registry=fake_host_registry,  # type: ignore[arg-type]
        exec_fn=fake_exec,
        agent_step_fn=fake_agent,
    )
    await asyncio.wait_for(
        runner.start_run(
            session_id=SESSION,
            workflow_id=WF_ID,
            host_id=HOST_ID,
            workspace=str(tmp_path),
            inputs={"implement_profile": "boost_deep"},
        ),
        timeout=5.0,
    )

    assert seen_candidates == [
        {"harness": "codex-native", "model": "gpt-6.3-astra", "effort": "xhigh"}
    ]
    assert removed_calls == []


@pytest.mark.asyncio
async def test_headless_agy_direct_exec_effort_clamping_and_verdict_without_on_fail(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server import workflow_runner as wr

    assert wr._split_agy_model_and_effort("gemini-4-carbon-xhigh", "xhigh") == (
        "gemini-4-carbon",
        "high",
    )
    assert wr._split_agy_model_and_effort("gemini-pro-orchestrator-neon", "high") == (
        "gemini-pro-orchestrator-neon",
        None,
    )
    assert wr._split_agy_model_and_effort("gemini-4-neon", "max") == ("gemini-4-neon", "xhigh")
    assert wr._split_agy_model_and_effort("gemini-4-hydrogen", None) == (
        "gemini-4-hydrogen",
        "medium",
    )

    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)
    journal.append(
        SESSION,
        "plan",
        {
            "name": "Headless agy review",
            "source": "workflow",
            "steps": [
                {
                    "id": "cross-review",
                    "name": "Review",
                    "goal": "Review diff.",
                    "agent": {"role_profile": "cross_review_adversarial", "read_only": True},
                }
            ],
        },
        workflow_id=WF_ID,
        idempotency_key="init:plan:agy",
    )

    worktree_dir = str(tmp_path / "wt")
    exec_calls: list[dict[str, Any]] = []
    ensure_connected_called = False

    async def fake_exec_on_host(*_args: Any, **kwargs: Any) -> HostExecOutcome:
        exec_calls.append(kwargs)
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout='{"result": "Defect found.\\nVERDICT: REJECT"}',
            stderr="",
            duration_ms=10,
        )

    async def fail_ensure_connected(**_kwargs: Any) -> tuple[Any, Any]:
        nonlocal ensure_connected_called
        ensure_connected_called = True
        raise AssertionError("antigravity-native must not spawn PTY TUI runner")

    agy_id = "22222222222222222222222222222222"
    fake_agent_store = SimpleNamespace(
        list=lambda **_kw: SimpleNamespace(
            data=[SimpleNamespace(id=agy_id, harness="antigravity-native")],
            has_more=False,
        )
    )
    fake_host_conn = SimpleNamespace(
        host_id=HOST_ID,
        hello=SimpleNamespace(
            name="workstation-a", configured_harnesses={"antigravity-native": True}
        ),
    )
    fake_host_registry = SimpleNamespace(
        online_host_ids=lambda: [HOST_ID],
        get=lambda hid: fake_host_conn if hid == HOST_ID else None,
    )
    monkeypatch.setattr(wr, "exec_command_on_host", fake_exec_on_host)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.ensure_runner_connected", fail_ensure_connected
    )

    app_state = SimpleNamespace(workflow_runner=None)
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
    await asyncio.wait_for(
        runner.start_run(
            session_id=SESSION,
            workflow_id=WF_ID,
            host_id=HOST_ID,
            workspace=str(tmp_path),
            inputs={"worktree": worktree_dir},
        ),
        timeout=5.0,
    )

    assert not ensure_connected_called
    assert len(exec_calls) == 1
    cmd = exec_calls[0]["commands"][0]
    assert "--sandbox" in cmd
    assert "--add-dir" in cmd
    assert str(tmp_path) in cmd
    assert "--disable-slash-commands" in cmd
    assert "--print --no-server" not in cmd
    assert '--print="$PROMPT"' in cmd
    assert cmd.index("--no-server") < cmd.index('--print="$PROMPT"')
    statuses = [
        e
        for e in journal.list_entries(SESSION).entries
        if e.kind == "status" and e.step == "cross-review"
    ]
    assert statuses[-1].content["status"] == "failed"
    assert "VERDICT: REJECT" in statuses[-1].content["text"]
    await runner.shutdown()


def test_build_agent_step_prompt_inlines_validated_prd_and_unattended_rule(tmp_path: Path) -> None:
    from omnigent.server import workflow_runner as wr

    prd_file = tmp_path / "tonverk-converter.md"
    prd_file.write_text(
        "# Tonverk PRD\n- Acceptance: Golden TOML tests must pass.\n", encoding="utf-8"
    )
    ctx = wr._RunContext(
        session_id=SESSION,
        workflow_id=WF_ID,
        host_id=HOST_ID,
        workspace=str(tmp_path),
        user_id="local",
        inputs={
            "prompt_or_plan": (
                "[SPE-1932] [SLICE-01] Build internal/ir\n"
                "- Validated PRD: `omnigent-factory/docs/prds/tonverk-converter.md`"
            )
        },
    )
    prompt = wr._build_agent_step_prompt(
        ctx,
        {"id": "implement", "name": "Implement Change", "goal": "${inputs.prompt_or_plan}"},
        feedback="",
        read_only=False,
        protected_paths=(),
        prd_root=tmp_path,
    )
    assert "Golden TOML tests must pass." in prompt
    assert "Do NOT call `request_user_input`" in prompt


def test_claude_max_primary_reviewer_needs_auth_skip_and_agy_60pct_bg_reserve() -> None:
    from omnigent.server import workflow_runner as wr

    assert wr._launch_args_for_agent_step("claude-native", read_only=True) == [
        "--permission-mode",
        "plan",
    ]
    assert wr._launch_args_for_agent_step("claude-native", read_only=False) == [
        "--permission-mode",
        "bypassPermissions",
    ]

    step = {"id": "cross-review", "agent": {"role_profile": "cross_review_adversarial"}}
    initial = resolve_role_candidate(step["agent"], is_background=True)
    assert (initial["harness"], initial["model"], initial["effort"]) == (
        "claude-native",
        "fable",
        "high",
    )

    agents = {
        "claude-native": "agent-claude",
        "antigravity-native": "agent-agy",
        "codex-native": "agent-codex",
    }
    ready = wr._select_available_candidates(
        step,
        initial,
        agents_by_harness=agents,
        configured_harnesses={
            "claude-native": True,
            "antigravity-native": True,
            "codex-native": True,
        },
    )
    assert [cand["harness"] for cand, _aid in ready] == [
        "claude-native",
        "antigravity-native",
        "codex-native",
    ]

    # Before `claude auth login` completes, needs-auth skips cleanly onto Antigravity -> Codex.
    needs_auth = wr._select_available_candidates(
        step,
        initial,
        agents_by_harness=agents,
        configured_harnesses={
            "claude-native": "needs-auth",
            "antigravity-native": True,
            "codex-native": True,
        },
    )
    assert [cand["harness"] for cand, _aid in needs_auth] == [
        "antigravity-native",
        "codex-native",
    ]

    # Single-seat Antigravity reserves 40% (60% used cap) in background -> overflows to Claude Max.
    overflow = resolve_role_candidate(
        {"role_profile": "implement_deep"},
        quota_pct_by_harness={"codex-native": 88.0, "antigravity-native": 65.0},
        is_background=True,
    )
    assert (overflow["harness"], overflow["model"]) == ("claude-native", "fable")


@pytest.mark.asyncio
async def test_protected_paths_retries_transient_host_offline_blip(tmp_path: Path) -> None:
    from omnigent.server import workflow_runner as wr

    HostExecError = wr.HostExecError
    HostExecOutcome = wr.HostExecOutcome

    db_uri = f"sqlite:///{tmp_path / 'offline_retry.db'}"
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.create_conversation(conversation_id=SESSION)
    journal = SessionJournalStore(db_uri)

    attempts = {"n": 0}

    async def flaky_exec(**_kwargs: Any) -> HostExecOutcome:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise HostExecError("host '66d4db9c751948aa80664f4344737bf4' is offline")
        return HostExecOutcome(
            status="ok",
            exit_code=0,
            stdout="#PROTECTED_SNAPSHOT_V1\n",
            stderr="",
            duration_ms=4,
        )

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=flaky_exec,
    )
    runner._protected_retry_delays_s = (0.01, 0.01)
    ctx = wr._RunContext(
        session_id=SESSION,
        workflow_id=WF_ID,
        host_id=HOST_ID,
        workspace=str(tmp_path),
        user_id="local",
        inputs={},
    )
    violation = await runner._check_protected_paths(
        ctx,
        host_id=HOST_ID,
        cwd=str(tmp_path),
        protected_paths=["README.md"],
        baseline={},
    )
    assert violation is None
    assert attempts["n"] == 2
    await runner.shutdown()


def test_workflow_session_without_agent_binding_builds_response_and_agy_usage(
    tmp_path: Path,
) -> None:
    import uuid

    from omnigent.server import workflow_runner as wr
    from omnigent.server.routes._sessions.orchestration import _build_session_response

    db_uri = f"sqlite:///{tmp_path / 'wf_snap.db'}"
    conversations = SqlAlchemyConversationStore(db_uri)
    wf_conv_id = uuid.uuid4().hex
    conv = conversations.create_conversation(
        conversation_id=wf_conv_id,
        agent_id=None,
        title="Workflow: repo-converge",
    )
    resp = _build_session_response(conv, [], "running")
    assert resp.id == wf_conv_id
    assert resp.agent_id is None
    assert resp.harness is None

    usage = wr._extract_agy_print_usage(
        '{"result": "VERDICT: APPROVE", "usage": {"input_tokens": 12000, "output_tokens": 800}}',
        prompt="review diff",
        reply="VERDICT: APPROVE",
        cli_model="gemini-4-neon",
    )
    assert usage["total_tokens"] == 12800
    assert usage["api_equivalent_usd"] > 0





