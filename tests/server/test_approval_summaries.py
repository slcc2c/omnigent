"""Tests for non-blocking plain-English approval summaries."""

from __future__ import annotations

import httpx
import pytest

from omnigent.server.approval_summaries import (
    cache_approval_summary,
    clear_approval_summary_cache,
    extract_summarizable_approval_text,
    get_cached_approval_summary,
    summarize_approval_async,
)
from omnigent.server.schemas import ElicitationRequestParams


@pytest.fixture(autouse=True)
def _reset_cache() -> object:
    clear_approval_summary_cache()
    yield
    clear_approval_summary_cache()


def test_extract_skips_interactive_forms_and_url_mode() -> None:
    ask = ElicitationRequestParams(
        mode="form",
        message="AskUserQuestion",
        ask_user_question={"questions": [{"question": "Pick one"}]},
    )
    assert extract_summarizable_approval_text(ask) is None

    plan = ElicitationRequestParams(
        mode="form",
        message="ExitPlanMode",
        exit_plan_mode={"plan": "# Plan"},
    )
    assert extract_summarizable_approval_text(plan) is None

    url_req = ElicitationRequestParams(
        mode="url",
        message="Authorize",
        url="https://auth.example.org/approve",
    )
    assert extract_summarizable_approval_text(url_req) is None

    shell = ElicitationRequestParams(
        mode="form",
        message="Approve shell command",
        phase="pre_tool_use",
        policy_name="approve_shell",
        command="rm -rf /tmp/build && make test",
        cwd="/workspace/app",
    )
    extracted = extract_summarizable_approval_text(shell)
    assert extracted is not None
    assert "rm -rf /tmp/build" in extracted
    assert "/workspace/app" in extracted


@pytest.mark.asyncio
async def test_summarize_returns_none_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_APPROVAL_SUMMARY_BASE_URL", raising=False)
    monkeypatch.delenv("OMNIGENT_APPROVAL_SUMMARY_MODEL", raising=False)
    params = ElicitationRequestParams(
        mode="form",
        message="Approve shell command",
        content_preview="git status",
    )
    assert await summarize_approval_async(params) is None


@pytest.mark.asyncio
async def test_summarize_returns_plain_text_and_degrades_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_APPROVAL_SUMMARY_BASE_URL", "https://llm.example.org/v1")
    monkeypatch.setenv("OMNIGENT_APPROVAL_SUMMARY_MODEL", "fast-summary-model")
    monkeypatch.setenv("OMNIGENT_APPROVAL_SUMMARY_API_KEY", "test-key")

    params = ElicitationRequestParams(
        mode="form",
        message="Approve shell command",
        command="pytest -q tests/",
    )

    class _OkClient:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def __aenter__(self) -> _OkClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **_kwargs: object) -> httpx.Response:
            assert url == "https://llm.example.org/v1/chat/completions"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Runs the test suite quietly."}}]},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", _OkClient)
    summary = await summarize_approval_async(params)
    assert summary == "Runs the test suite quietly."

    class _TimeoutClient(_OkClient):
        async def post(self, url: str, **_kwargs: object) -> httpx.Response:
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "AsyncClient", _TimeoutClient)
    assert await summarize_approval_async(params, timeout_s=0.1) is None


def test_cache_roundtrip_and_lru() -> None:
    cache_approval_summary("elicit_1", "  Deletes temporary build output.  ")
    assert get_cached_approval_summary("elicit_1") == "Deletes temporary build output."
    assert get_cached_approval_summary("missing") is None
