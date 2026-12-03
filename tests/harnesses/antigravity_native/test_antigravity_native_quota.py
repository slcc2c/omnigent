"""Tests for Slice C: cached agy RetrieveUserQuotaSummary probe and bucket filtering."""

from __future__ import annotations

import json
from collections.abc import Iterator

import httpx
import pytest

from omnigent.harnesses.antigravity_native import rpc
from omnigent.harnesses.antigravity_native.rpc import (
    clear_quota_summary_cache,
    filter_exhausted_models_by_quota,
    get_cached_quota_summary,
    retrieve_user_quota_summary,
)


@pytest.fixture(autouse=True)
def _reset_rpc_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    clear_quota_summary_cache()
    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", None)
    yield
    clear_quota_summary_cache()


def test_retrieve_user_quota_summary_posts_connect_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            content=json.dumps(
                {
                    "response": {
                        "buckets": [{"bucketId": "gemini", "remainingFraction": 0.75}],
                    }
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    monkeypatch.setattr(rpc, "_HTTP_TRANSPORT", httpx.MockTransport(_handler))
    monkeypatch.setattr(rpc, "_csrf_token_for_port", lambda _port: "tok")

    summary = retrieve_user_quota_summary(52548)
    assert seen_urls == [
        "https://127.0.0.1:52548/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
    ]
    assert summary == {"buckets": [{"bucketId": "gemini", "remainingFraction": 0.75}]}


def test_get_cached_quota_summary_caches_for_ttl_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def _fetch(port: int) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"buckets": [{"bucketId": f"gemini-{port}", "remainingFraction": 0.5}]}

    monkeypatch.setattr(rpc, "retrieve_user_quota_summary", _fetch)

    first = get_cached_quota_summary(port=52548, ttl_s=120.0, now=1000.0)
    second = get_cached_quota_summary(port=52548, ttl_s=120.0, now=1050.0)
    third = get_cached_quota_summary(port=52548, ttl_s=120.0, now=1121.0)
    assert first == second == third
    assert calls == 2

    # RPC error fails open to None without raising.
    def _boom(_port: int) -> dict[str, object]:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(rpc, "retrieve_user_quota_summary", _boom)
    assert get_cached_quota_summary(port=52549, ttl_s=120.0, now=2000.0) is None


def test_filter_exhausted_models_by_quota_excludes_zero_remaining_buckets() -> None:
    models = [
        "Gemini 3.5 Flash Lite",
        "Gemini 4 Neon (High)",
        "Orchestrator (Neon)",
        "Claude Sonnet 5.5",
    ]
    # Gemini bucket exhausted -> drop Gemini/Orchestrator models, keep 3P.
    gemini_zero = {
        "buckets": [
            {"bucketId": "gemini", "remainingFraction": 0},
            {"bucketId": "claude_3p", "remainingFraction": 0.8},
        ]
    }
    assert filter_exhausted_models_by_quota(models, gemini_zero) == ["Claude Sonnet 5.5"]

    # 3P bucket exhausted -> drop 3P models, keep Gemini.
    third_party_zero = {
        "buckets": [
            {"bucketId": "gemini", "remainingFraction": 0.6},
            {"bucketId": "third_party_claude", "remainingFraction": 0.0},
        ]
    }
    assert filter_exhausted_models_by_quota(models, third_party_zero) == [
        "Gemini 3.5 Flash Lite",
        "Gemini 4 Neon (High)",
        "Orchestrator (Neon)",
    ]

    # None or healthy summary keeps all models (fail open).
    assert filter_exhausted_models_by_quota(models, None) == models
    assert filter_exhausted_models_by_quota(models, {"buckets": []}) == models
