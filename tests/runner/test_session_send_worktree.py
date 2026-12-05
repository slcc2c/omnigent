"""Unit tests for git worktree isolation in ``sys_session_send``."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.runner.tool_dispatch import _execute_subagent_tool
from omnigent.server.schemas import SessionCreateRequest
from omnigent.tools.builtins.spawn import SysSessionSendTool


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "alice@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Alice Example"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("initial\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _mock_parent_spec() -> Any:
    sub = SimpleNamespace(
        name="pi",
        executor=SimpleNamespace(config={"harness": "pi"}, reasoning_effort=None, model=None),
    )
    return SimpleNamespace(name="polly", sub_agents=[sub], tools={})


def _mock_server_client(
    *,
    parent_workspace: str,
    existing_children: list[dict[str, Any]] | None = None,
    recorded_creates: list[dict[str, Any]],
) -> httpx.AsyncClient:
    children = existing_children or []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/v1/sessions/conv_parent":
            return httpx.Response(
                200,
                json={
                    "id": "conv_parent",
                    "agent_id": "ag_polly",
                    "workspace": parent_workspace,
                },
            )
        if request.method == "GET" and path == "/v1/sessions/conv_parent/child_sessions":
            return httpx.Response(200, json={"data": children})
        if request.method == "GET" and path == "/v1/sessions/conv_parent/events":
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and path == "/v1/sessions":
            body = json.loads(request.content.decode("utf-8"))
            # Validate against the real server SessionCreateRequest contract.
            SessionCreateRequest.model_validate(body)
            recorded_creates.append(body)
            return httpx.Response(
                201,
                json={"id": "conv_child_1", "session_id": "conv_child_1"},
            )
        if request.method == "POST" and path == "/v1/sessions/conv_child_1/events":
            return httpx.Response(200, json={"ok": True})
        if request.method == "PATCH" and path == "/v1/sessions/conv_child_1":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": f"unhandled {request.method} {path}"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")


def test_sys_session_send_schema_exposes_cwd_and_worktree() -> None:
    schema = SysSessionSendTool(sub_specs={}).get_schema()
    any_of = schema["function"]["parameters"]["properties"]["args"]["anyOf"]
    obj_branch = next(branch for branch in any_of if branch.get("type") == "object")
    assert "cwd" in obj_branch["properties"]
    assert "worktree" in obj_branch["properties"]


@pytest.mark.asyncio
async def test_implement_purpose_provisions_isolated_git_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    _init_git_repo(repo)
    recorded_creates: list[dict[str, Any]] = []
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async with _mock_server_client(
        parent_workspace=str(repo),
        recorded_creates=recorded_creates,
    ) as client:
        raw_handle = await _execute_subagent_tool(
            {
                "agent": "pi",
                "title": "fix-chat-banner",
                "args": {"purpose": "implement", "input": "Fix the banner error check."},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_mock_parent_spec(),
            session_inbox=inbox,
        )

    handle = json.loads(raw_handle)
    assert handle["conversation_id"] == "conv_child_1"
    assert "workspace" in handle
    child_ws = Path(handle["workspace"])
    assert child_ws.is_dir()
    assert child_ws.resolve() != repo.resolve()
    assert handle["git_branch"].startswith("omni/fix-chat-banner-")
    assert len(recorded_creates) == 1
    assert recorded_creates[0]["workspace"] == handle["workspace"]
    assert recorded_creates[0]["git"] == {
        "branch_name": handle["git_branch"],
        "existing_worktree": True,
    }


@pytest.mark.asyncio
async def test_review_purpose_skips_worktree_creation_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    _init_git_repo(repo)
    recorded_creates: list[dict[str, Any]] = []
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async with _mock_server_client(
        parent_workspace=str(repo),
        recorded_creates=recorded_creates,
    ) as client:
        raw_handle = await _execute_subagent_tool(
            {
                "agent": "pi",
                "title": "review-chat-banner",
                "args": {"purpose": "review", "input": "Review the saved diff."},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_mock_parent_spec(),
            session_inbox=inbox,
        )

    handle = json.loads(raw_handle)
    assert "workspace" not in handle
    assert "git_branch" not in handle
    assert "workspace" not in recorded_creates[0]
    assert "git" not in recorded_creates[0]


@pytest.mark.asyncio
async def test_explicit_cwd_binds_existing_directory_and_continuation_rejects_cwd(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "sample-repo"
    custom_dir = tmp_path / "existing-wt"
    repo.mkdir()
    custom_dir.mkdir()
    recorded_creates: list[dict[str, Any]] = []
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async with _mock_server_client(
        parent_workspace=str(repo),
        recorded_creates=recorded_creates,
    ) as client:
        raw_handle = await _execute_subagent_tool(
            {
                "agent": "pi",
                "title": "custom-wt-task",
                "args": {
                    "purpose": "implement",
                    "cwd": str(custom_dir),
                    "input": "Use existing directory.",
                },
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_mock_parent_spec(),
            session_inbox=inbox,
        )

    handle = json.loads(raw_handle)
    assert handle["workspace"] == str(custom_dir.resolve())
    assert recorded_creates[0]["workspace"] == str(custom_dir.resolve())
    assert "git" not in recorded_creates[0]

    # Continuation send to an existing session rejects cwd/worktree overrides.
    async with _mock_server_client(
        parent_workspace=str(repo),
        existing_children=[
            {
                "id": "conv_child_1",
                "title": "pi:custom-wt-task",
                "tool": "pi",
                "session_name": "custom-wt-task",
                "busy": False,
            }
        ],
        recorded_creates=recorded_creates,
    ) as client:
        err = await _execute_subagent_tool(
            {
                "agent": "pi",
                "title": "custom-wt-task",
                "args": {"cwd": str(custom_dir), "input": "Continue work."},
            },
            server_client=client,
            conversation_id="conv_parent",
            agent_spec=_mock_parent_spec(),
            session_inbox=inbox,
        )
    assert err.startswith("Error: sys_session_send 'cwd'/'worktree' applies only")
