"""Tests for deterministic saved-workflow short-circuit in scheduled/fire.py."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.server.routes._host_exec import HostExecOutcome
from omnigent.server.scheduled.fire import FireDeps, build_run_now, muted_labels
from omnigent.server.workflow_runner import WorkflowRunner
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from omnigent.stores.session_journal_store import SessionJournalStore
from omnigent.stores.workflow_store import WorkflowStore


async def _fire_deterministic_check(
    tmp_path: Path, *, exit_code: int
) -> tuple[list[str], list[list[str]], Any, Any]:
    db_uri = f"sqlite:///{tmp_path / f'sched_det_{exit_code}.db'}"
    conversations = SqlAlchemyConversationStore(db_uri)
    journal = SessionJournalStore(db_uri)
    wf_store = WorkflowStore(db_uri)
    sched_store = SqlAlchemyScheduledTaskStore(db_uri)

    wf = wf_store.create(
        name=f"zero-dollar-check-{exit_code}",
        description="Deterministic check-only health probe.",
        user_id=None,
        steps=[
            {
                "id": "probe",
                "name": "Health Probe",
                "kind": "check",
                "check": {"commands": ["echo probe"]},
            }
        ],
    )

    executed: list[list[str]] = []

    async def fake_exec(**kwargs: Any) -> HostExecOutcome:
        executed.append(list(kwargs.get("commands") or []))
        return HostExecOutcome(
            status="ok" if exit_code == 0 else "failed",
            exit_code=exit_code,
            stdout="ok\n" if exit_code == 0 else "",
            stderr="" if exit_code == 0 else "probe failed\n",
            duration_ms=4,
            error=None if exit_code == 0 else "probe failed",
        )

    runner = WorkflowRunner(
        conversation_store=conversations,
        journal_store=journal,
        exec_fn=fake_exec,
    )
    app_state = SimpleNamespace(
        workflow_runner=runner,
        workflows_enabled=True,
        feature_flags=SimpleNamespace(enabled=lambda *_a, **_kw: True),
    )

    host_id = uuid.uuid4().hex
    agent_id = uuid.uuid4().hex
    task = sched_store.create(
        scheduled_task_id=uuid.uuid4().hex,
        name=f"Daily Zero-Dollar Check ({exit_code})",
        prompt=f'$workflow Run the saved workflow "{wf.name}" (ID {wf.id}).',
        rrule="FREQ=DAILY;BYHOUR=8;BYMINUTE=45",
        user_id=None,
        agent_id=agent_id,
        timezone="UTC",
        host_id=host_id,
        workspace=str(tmp_path),
        session_mode="new",
        notifications=True,
    )

    dispatch_calls: list[str] = []

    async def fake_dispatch(conv: Any, _effective: Any) -> None:
        dispatch_calls.append(conv.id)

    fake_host_registry = SimpleNamespace(
        get=lambda hid: SimpleNamespace(host_id=hid, workspace_root=str(tmp_path))
        if hid == host_id
        else None,
        online_host_ids=lambda: [host_id],
        list_hosts=lambda: [SimpleNamespace(host_id=host_id)],
    )
    fake_agent = SimpleNamespace(
        id=agent_id,
        name="example-agent",
        user_id=None,
        operator_authored=True,
        session_id=None,
        created_by=None,
        deleted_at=None,
        bundle_location="example-bundle",
        cwd=None,
        harness=None,
    )
    fake_agent_store = SimpleNamespace(get=lambda aid: fake_agent if aid == agent_id else None)

    deps = FireDeps(
        scheduled_task_store=sched_store,
        agent_store=fake_agent_store,
        conversation_store=conversations,
        permission_store=None,
        host_store=None,
        host_registry=fake_host_registry,
        app_state=app_state,
        single_user_owner="local",
    )

    run_now = build_run_now(deps, launch_dispatch=fake_dispatch)
    await run_now(0, task.id)

    run = None
    for _ in range(80):
        runs, _ = sched_store.list_runs(task.id)
        if runs and runs[0].status in ("succeeded", "failed"):
            run = runs[0]
            break
        await asyncio.sleep(0.05)

    assert run is not None
    conv = conversations.get_conversation(run.conversation_id) if run.conversation_id else None
    return dispatch_calls, executed, run, conv


@pytest.mark.asyncio
async def test_scheduled_deterministic_check_skips_llm_runner_and_mutes_green_run(
    tmp_path: Path,
) -> None:
    dispatch_calls, executed, run, conv = await _fire_deterministic_check(tmp_path, exit_code=0)
    assert dispatch_calls == [], "Deterministic workflow must never launch an outer LLM runner"
    assert executed == [["echo probe"]]
    assert run.status == "succeeded"
    assert conv is not None
    assert conv.live_status == "idle"
    expected_mute = muted_labels("local")
    assert expected_mute and expected_mute.items() <= (conv.labels or {}).items()


@pytest.mark.asyncio
async def test_scheduled_deterministic_check_failure_records_failed_without_muting(
    tmp_path: Path,
) -> None:
    dispatch_calls, executed, run, conv = await _fire_deterministic_check(tmp_path, exit_code=1)
    assert dispatch_calls == []
    assert executed == [["echo probe"]]
    assert run.status == "failed"
    assert conv is not None
    assert conv.live_status == "failed"
    expected_mute = muted_labels("local")
    assert expected_mute and not (expected_mute.items() <= (conv.labels or {}).items())
