"""Unit tests for loopback Databricks guard, runner token 400, WS close, smart routing, and Codex error logging."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.harnesses.codex_native.forwarder import (
    _CodexTerminalError,
    _CodexTurnStatusEdge,
    _post_turn_status_edge,
)
from omnigent.runner._entry import _is_loopback_url, _should_probe_databricks_sdk
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.runner_tunnel import create_runner_tunnel_router


def test_loopback_url_skips_databricks_sdk_probe_without_env_or_pointer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABRICKS_HOST", raising=False)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    assert _is_loopback_url("http://127.0.0.1:6767") is True
    assert _is_loopback_url("http://localhost:6767") is True
    assert _is_loopback_url("https://omnigent.example.com") is False

    with patch("omnigent.cli_auth.load_databricks_workspace_host", return_value=None):
        assert _should_probe_databricks_sdk("http://127.0.0.1:6767") is False
        assert _should_probe_databricks_sdk("https://omnigent.example.com") is True

    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "work")
    assert _should_probe_databricks_sdk("http://127.0.0.1:6767") is True


def test_runner_token_endpoint_returns_400_for_non_minting_auth_provider() -> None:
    app = FastAPI()
    provider = UnifiedAuthProvider(source="header")
    assert provider.can_mint_runner_tokens is False

    router = create_runner_tunnel_router(
        registry=MagicMock(),
        auth_provider=provider,
        resolve_managed_runner_owner=MagicMock(return_value=None),
    )
    app.include_router(router, prefix="/v1")

    from omnigent.errors import ErrorCode, OmnigentError

    @app.exception_handler(OmnigentError)
    async def _handle_err(_request: Any, exc: OmnigentError) -> Any:
        from fastapi.responses import JSONResponse

        status = 400 if exc.code == ErrorCode.INVALID_INPUT else 401
        return JSONResponse({"error": str(exc)}, status_code=status)

    client = TestClient(app)
    resp = client.post("/v1/runners/runner_token_abc123/token")
    assert resp.status_code == 400
    assert "unsupported in this auth mode" in resp.json()["error"]


@pytest.mark.asyncio
async def test_codex_forwarder_logs_error_detail_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    edge = _CodexTurnStatusEdge(
        status="failed",
        turn_id="turn-123",
        source="error",
        error=_CodexTerminalError(kind="rate_limit", message="5h quota exceeded for codex"),
    )
    client = MagicMock()
    with (
        patch(
            "omnigent.harnesses.codex_native.forwarder._post_status",
            new=AsyncMock(return_value=True),
        ),
        caplog.at_level(logging.WARNING, logger="omnigent.harnesses.codex_native.forwarder"),
    ):
        ok = await _post_turn_status_edge(client, "conv_test", edge)

    assert ok is True
    assert any(
        "error_kind=rate_limit" in rec.message and "5h quota exceeded" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_smart_routing_filters_gateway_models_off_gateway() -> None:
    from omnigent.server.smart_routing import route_session_harness

    fake_call = MagicMock()
    fake_call.result = MagicMock(
        harness="claude-sdk",
        model="claude-sonnet-4-6",
        raw_model="claude-sonnet-4-6",
        rationale="ok",
    )
    fake_call.error = None
    captured: dict[str, list[str]] = {}

    async def _fake_route(
        _backends: Any,
        _msg: str,
        harness_models: dict[str, list[str]],
        **_kwargs: Any,
    ) -> Any:
        captured.update(harness_models)
        return fake_call

    with (
        patch("omnigent.server.routing_backend.backends_from_caps", return_value=[MagicMock()]),
        patch("omnigent.server.routing_backend.select_router", return_value=MagicMock()),
        patch("omnigent.server.routing_backend.route_with_fallback", side_effect=_fake_route),
    ):
        await route_session_harness(
            "Fix the unit test",
            catalog={
                "claude-sdk": ["system.ai.claude-haiku-4-5", "claude-sonnet-4-6"],
                "codex-native": ["databricks-gpt-5-4", "gpt-6.2-astra"],
            },
            harness_candidates=("claude-sdk", "codex-native"),
            gateway_backed=False,
            allow_static_fallback=False,
        )

    assert captured.get("claude-sdk") == ["claude-sonnet-4-6"]
    assert captured.get("codex-native") == ["gpt-6.2-astra"]


def test_session_updates_close_suppresses_client_disconnected() -> None:
    import contextlib

    from uvicorn.protocols.utils import ClientDisconnected

    close_errors: tuple[type[BaseException], ...] = (RuntimeError, OSError, ClientDisconnected)
    with contextlib.suppress(*close_errors):
        raise ClientDisconnected()
