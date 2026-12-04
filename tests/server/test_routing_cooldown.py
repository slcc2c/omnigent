"""Tests for Slice C: per-(host, harness_family) routing cooldown circuit breaker."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from omnigent.server.routing_cooldown import (
    COOLDOWN_ENV_VAR,
    DEFAULT_COOLDOWN_SECONDS,
    RoutingCooldownTracker,
    default_cooldown_seconds,
    format_skip_note,
    get_routing_cooldown_tracker,
    is_rate_limit_error,
    maybe_trip_cooldown_from_error,
    parse_reset_timestamp,
)
from omnigent.server.smart_routing import RoutingResult, route_session_harness


@pytest.fixture(autouse=True)
def _reset_cooldown_tracker() -> Iterator[None]:
    get_routing_cooldown_tracker().clear()
    yield
    get_routing_cooldown_tracker().clear()


class _FakeRoutingClient:
    def __init__(self, result: RoutingResult | None) -> None:
        self._result = result
        self.offered: list[dict[str, list[str]]] = []

    async def route(
        self,
        user_message: str,
        available_models: dict[str, list[str]],
        **_kwargs: Any,
    ) -> RoutingResult | None:
        del user_message
        self.offered.append({k: list(v) for k, v in available_models.items()})
        return self._result


class _FakeCaps:
    def __init__(self, routing_client: Any) -> None:
        self.routing_client = routing_client
        self.routing_backends = None
        self.policy_llm_connection_factory = None


def test_default_cooldown_seconds_respects_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(COOLDOWN_ENV_VAR, raising=False)
    assert default_cooldown_seconds() == DEFAULT_COOLDOWN_SECONDS == 2700.0

    monkeypatch.setenv(COOLDOWN_ENV_VAR, "600")
    assert default_cooldown_seconds() == 600.0

    monkeypatch.setenv(COOLDOWN_ENV_VAR, "invalid")
    assert default_cooldown_seconds() == DEFAULT_COOLDOWN_SECONDS


@pytest.mark.parametrize(
    ("message", "code", "expected"),
    [
        ("HTTP 429 Too Many Requests", None, True),
        ("You have hit your limit for today", None, True),
        ("Usage limit reached; try again later", None, True),
        ("Quota exceeded for model family", None, True),
        ("Rate limit exceeded", None, True),
        (None, "rate_limit_error", True),
        ("SyntaxError: invalid token", "runtime_error", False),
    ],
)
def test_is_rate_limit_error_detection(
    message: str | None, code: str | None, expected: bool
) -> None:
    assert is_rate_limit_error(message, code) is expected


def test_parse_reset_timestamp_iso_and_relative() -> None:
    now = 1_764_780_000.0
    iso_ts = parse_reset_timestamp("Quota exceeded; resets at 2025-12-03T17:30:00Z", now=now)
    assert iso_ts is not None
    assert iso_ts > now

    rel_ts = parse_reset_timestamp("Rate limit reached; try again in 15 minutes", now=now)
    assert rel_ts == pytest.approx(now + 900.0)

    rel_hours = parse_reset_timestamp("Hit your limit; resets in 1h 30m", now=now)
    assert rel_hours == pytest.approx(now + 5400.0)

    assert parse_reset_timestamp("Generic 429 error", now=now) is None


def test_tracker_excludes_cooled_family_and_fails_open_when_all_cooled() -> None:
    tracker = RoutingCooldownTracker()
    now = 1_764_780_000.0
    tracker.trip("host_a", "claude", reason="HTTP 429", ttl_seconds=600, now=now)

    kept, skipped = tracker.filter_candidates(
        "host_a",
        ["claude-native", "codex-native", "antigravity-native"],
        now=now + 10,
    )
    assert kept == ["codex-native", "antigravity-native"]
    assert len(skipped) == 1
    assert skipped[0][0] == "claude"
    note = format_skip_note(skipped)
    assert "Skipped claude (rate-limited until " in note

    # Different host is unaffected.
    other_kept, other_skipped = tracker.filter_candidates(
        "host_b",
        ["claude-native", "codex-native"],
        now=now + 10,
    )
    assert other_kept == ["claude-native", "codex-native"]
    assert other_skipped == []

    # Fail open when every available family is cooled down.
    tracker.trip("host_a", "gpt", reason="HTTP 429", ttl_seconds=600, now=now)
    tracker.trip("host_a", "gemini", reason="HTTP 429", ttl_seconds=600, now=now)
    all_kept, all_skipped = tracker.filter_candidates(
        "host_a",
        ["claude-native", "codex-native", "antigravity-native"],
        now=now + 10,
    )
    assert all_kept == ["claude-native", "codex-native", "antigravity-native"]
    assert all_skipped == []

    # Expired entries clear automatically.
    assert tracker.is_cooled_down("host_a", "claude", now=now + 601) is None


@pytest.mark.asyncio
async def test_route_session_harness_skips_cooled_family_and_appends_note() -> None:
    maybe_trip_cooldown_from_error(
        "host_1",
        "claude-native",
        message="HTTP 429 rate limit exceeded; try again in 30 minutes",
        source="turn_error",
    )
    routing_client = _FakeRoutingClient(
        RoutingResult(model="gpt-5.4-mini", rationale="simple task", harness="codex-native")
    )
    catalog = {
        "claude-native": ["claude-sonnet-5-5"],
        "codex-native": ["gpt-5.4-mini"],
    }
    with patch("omnigent.runtime._globals._caps", new=_FakeCaps(routing_client)):
        harness, model, verdict, error = await route_session_harness(
            "fix typo",
            harness_candidates=("claude-native", "codex-native"),
            catalog=catalog,
            gateway_backed=False,
            allow_static_fallback=False,
            host_id="host_1",
        )

    assert error is None
    assert (harness, model) == ("codex-native", "gpt-5.4-mini")
    assert list(routing_client.offered[0]) == ["codex-native"]
    assert verdict is not None
    assert "Skipped claude (rate-limited until " in verdict["rationale"]


@pytest.mark.asyncio
async def test_v1_status_exposes_active_cooldowns(client: httpx.AsyncClient) -> None:
    get_routing_cooldown_tracker().trip(
        "host_status",
        "claude",
        reason="HTTP 429 quota exceeded",
        source="turn_error",
        ttl_seconds=1800,
    )

    resp = await client.get("/v1/status")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert isinstance(body["routing_cooldowns"], list)
    assert len(body["routing_cooldowns"]) == 1
    row = body["routing_cooldowns"][0]
    assert row["host"] == "host_status"
    assert row["harness_family"] == "claude"
    assert row["source"] == "turn_error"
    assert row["remaining_seconds"] > 0


@pytest.mark.parametrize(
    "message",
    [
        "You've hit your limit · resets Dec 5 at 3pm",
        "You are out of extra usage until next week",
        "Weekly limit reached for your plan",
        "Your credit balance is too low to continue",
        "Monthly spending limit exceeded",
        "Codex stopped the goal: token budget reached.",
        "Billing limit reached (insufficient_quota)",
    ],
)
def test_is_rate_limit_error_detects_weekly_and_billing_phrases(message: str) -> None:
    assert is_rate_limit_error(message) is True


def test_parse_reset_timestamp_human_dates_up_to_seven_days() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 12, 3, 18, 0, tzinfo=UTC).timestamp()
    ts = parse_reset_timestamp("You've hit your limit · resets Dec 5 at 3pm UTC", now=now)
    assert ts is not None
    expected = datetime(2026, 12, 5, 15, 0, tzinfo=UTC).timestamp()
    assert ts == pytest.approx(expected)

    # Year rollover: Dec 30 -> Jan 2 within 7-day horizon.
    year_end = datetime(2026, 12, 30, 12, 0, tzinfo=UTC).timestamp()
    ts_next_year = parse_reset_timestamp(
        "Quota exhausted; resets Jan 2, 9:30 AM UTC", now=year_end
    )
    assert ts_next_year is not None
    expected_next = datetime(2027, 1, 2, 9, 30, tzinfo=UTC).timestamp()
    assert ts_next_year == pytest.approx(expected_next)

    # Beyond 7-day horizon is ignored so caller falls back safely.
    assert parse_reset_timestamp("Quota exhausted; resets Dec 20 at 3pm UTC", now=now) is None


def test_global_scope_applies_across_hosts_and_persists_to_disk(tmp_path: Any) -> None:
    import time

    storage = tmp_path / "routing_cooldowns.json"
    now = time.time()
    tracker = RoutingCooldownTracker(storage_path=storage)
    tracker.trip(
        "host_a",
        "claude",
        reason="weekly limit",
        source="turn_error",
        ttl_seconds=3600,
        global_scope=True,
        now=now,
    )
    assert storage.is_file()

    # Global cooldown blocks both host_a and host_b.
    for host in ("host_a", "host_b"):
        kept, skipped = tracker.filter_candidates(
            host, ["claude-native", "codex-native"], now=now + 30
        )
        assert kept == ["codex-native"]
        assert len(skipped) == 1 and skipped[0][0] == "claude"

    # Fresh tracker instance reloads persisted entries and prunes expired ones.
    reloaded = RoutingCooldownTracker(storage_path=storage)
    assert reloaded.is_cooled_down("host_b", "claude", now=now + 60) is not None
    assert reloaded.is_cooled_down("host_b", "claude", now=now + 3601) is None


@pytest.mark.asyncio
async def test_pinned_cooled_harness_appends_warning_to_rationale() -> None:
    get_routing_cooldown_tracker().trip(
        "host_pin",
        "claude",
        reason="weekly cap",
        source="manual",
        ttl_seconds=1800,
        global_scope=True,
    )
    routing_client = _FakeRoutingClient(
        RoutingResult(model="claude-sonnet-5-5", rationale="simple task", harness="claude-native")
    )
    with patch("omnigent.runtime._globals._caps", new=_FakeCaps(routing_client)):
        harness, model, verdict, error = await route_session_harness(
            "fix typo",
            harness_candidates=("claude-native",),
            catalog={"claude-native": ["claude-sonnet-5-5"]},
            gateway_backed=False,
            allow_static_fallback=False,
            host_id="host_pin",
        )
    assert error is None
    assert (harness, model) == ("claude-native", "claude-sonnet-5-5")
    assert verdict is not None
    assert "Warning: claude is currently rate-limited until " in verdict["rationale"]


@pytest.mark.asyncio
async def test_routing_cooldowns_rest_endpoints_set_list_and_clear(
    client: httpx.AsyncClient,
) -> None:
    post_resp = await client.post(
        "/v1/routing/cooldowns",
        json={
            "harness_family": "claude",
            "duration_seconds": 900,
            "reason": "weekly cap reached",
        },
    )
    assert post_resp.status_code == 200, post_resp.text
    created = post_resp.json()["cooldown"]
    assert created["host"] == "*"
    assert created["harness_family"] == "claude"
    assert created["source"] == "manual"

    list_resp = await client.get("/v1/routing/cooldowns")
    assert list_resp.status_code == 200
    assert len(list_resp.json()["cooldowns"]) == 1

    del_resp = await client.delete("/v1/routing/cooldowns/claude")
    assert del_resp.status_code == 200
    assert del_resp.json()["cleared"] == 1
    assert del_resp.json()["cooldowns"] == []
