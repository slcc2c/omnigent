"""Tests for Slice B: cache-preserving mid-session upward model escalation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from omnigent.runner.subagent_routing import ROUTING_AUTO_MODEL_LABEL_KEY
from omnigent.server.routes._sessions import orchestration


def _conv(model_override: str | None, labels: dict[str, str] | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id="conv_esc",
        host_id=None,
        model_override=model_override,
        labels=dict(labels or {}),
        parent_conversation_id=None,
    )


@pytest.mark.asyncio
async def test_ordinary_followup_skips_escalation_with_zero_router_calls() -> None:
    conv = _conv("claude-haiku-5-5", {ROUTING_AUTO_MODEL_LABEL_KEY: "claude-haiku-5-5"})
    route_mock = AsyncMock()
    with patch("omnigent.server.smart_routing.route_turn_or_decline", route_mock):
        model, verdict = await orchestration._maybe_escalate_turn_model(
            "conv_esc",
            conv,  # type: ignore[arg-type]
            "now update the docstring too",
            harness="claude-native",
            runner_client=None,
            host_store=None,
        )
    assert (model, verdict) == (None, None)
    route_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_user_pick_is_never_overwritten_on_trigger() -> None:
    conv = _conv("claude-sonnet-5-5", {ROUTING_AUTO_MODEL_LABEL_KEY: "claude-haiku-5-5"})
    route_mock = AsyncMock()
    with patch("omnigent.server.smart_routing.route_turn_or_decline", route_mock):
        model, verdict = await orchestration._maybe_escalate_turn_model(
            "conv_esc",
            conv,  # type: ignore[arg-type]
            "/grill-me on this architecture",
            harness="claude-native",
            runner_client=None,
            host_store=None,
        )
    assert (model, verdict) == (None, None)
    route_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_router_owned_low_tier_escalates_upward_on_trigger() -> None:
    conv = _conv("claude-haiku-5-5", {ROUTING_AUTO_MODEL_LABEL_KEY: "claude-haiku-5-5"})
    catalog = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
    route_mock = AsyncMock(
        return_value=(
            "claude-opus-5-5",
            {"model": "claude-opus-5-5", "rationale": "COMPLEX task", "router_source": "oss-llm"},
            None,
        )
    )
    with (
        patch.object(orchestration, "_native_turn_catalog", AsyncMock(return_value=catalog)),
        patch("omnigent.server.smart_routing.route_turn_or_decline", route_mock),
    ):
        model, verdict = await orchestration._maybe_escalate_turn_model(
            "conv_esc",
            conv,  # type: ignore[arg-type]
            "/plan the database migration",
            harness="claude-native",
            runner_client=None,
            host_store=None,
        )
    assert model == "claude-opus-5-5"
    assert verdict is not None
    assert verdict["model"] == "claude-opus-5-5"
    route_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_already_at_top_tier_skips_escalation() -> None:
    conv = _conv("claude-opus-5-5", {ROUTING_AUTO_MODEL_LABEL_KEY: "claude-opus-5-5"})
    catalog = ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"]
    route_mock = AsyncMock()
    with (
        patch.object(orchestration, "_native_turn_catalog", AsyncMock(return_value=catalog)),
        patch("omnigent.server.smart_routing.route_turn_or_decline", route_mock),
    ):
        model, verdict = await orchestration._maybe_escalate_turn_model(
            "conv_esc",
            conv,  # type: ignore[arg-type]
            "/plan the next phase",
            harness="claude-native",
            runner_client=None,
            host_store=None,
        )
    assert (model, verdict) == (None, None)
    route_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_escalation_deterministically_elevates_when_router_declines() -> None:
    conv = _conv(
        "Gemini 4 Hydrogen (Medium)",
        {ROUTING_AUTO_MODEL_LABEL_KEY: "Gemini 4 Hydrogen (Medium)"},
    )
    catalog = [
        "Gemini 3.5 Flash Lite",
        "Gemini 4 Hydrogen (Medium)",
        "Gemini 4 Carbon (High)",
    ]
    route_mock = AsyncMock(return_value=(None, None, "router unavailable"))
    with (
        patch.object(orchestration, "_native_turn_catalog", AsyncMock(return_value=catalog)),
        patch("omnigent.server.smart_routing.route_turn_or_decline", route_mock),
    ):
        model, verdict = await orchestration._maybe_escalate_turn_model(
            "conv_esc",
            conv,  # type: ignore[arg-type]
            "deep dive into this concurrency bug",
            harness="antigravity-native",
            runner_client=None,
            host_store=None,
        )
    assert model == "Gemini 4 Carbon (High)"
    assert verdict is not None
    assert verdict["router_source"] == "escalation"
