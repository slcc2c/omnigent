"""The session model listing fills a missing CLI-login probe catalog before reading it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import omnigent.harnesses.claude_native.main as claude_native
import omnigent.models.model_catalog as model_catalog
from omnigent.models import model_catalog_store
from omnigent.onboarding.provider_config import SUBSCRIPTION_KIND
from omnigent.runner import model_option_routes


def _spec(*harnesses: str) -> SimpleNamespace:
    def _worker(harness: str) -> SimpleNamespace:
        return SimpleNamespace(
            executor=SimpleNamespace(config={"harness": harness}, type="omnigent")
        )

    first, *rest = harnesses
    spec = _worker(first)
    spec.sub_agents = [_worker(harness) for harness in rest]
    return spec


@pytest.fixture
def warm_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    """Point the store at a temp dir and stub the Claude launch seams."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    probe = AsyncMock(return_value=[{"id": "claude-haiku-5-5"}])
    monkeypatch.setattr(claude_native, "claude_launch_catalog", probe)
    monkeypatch.setattr(claude_native, "claude_catalog_fingerprint", lambda _config: "fp")
    monkeypatch.setattr(claude_native, "managed_claude_gateway_signal", lambda: (None, False))
    monkeypatch.setattr(
        model_catalog,
        "resolve_model_provider",
        lambda _spec, _harness: model_catalog.ResolvedModelProvider(
            kind=SUBSCRIPTION_KIND, cli="claude"
        ),
    )
    return probe


@pytest.mark.asyncio
async def test_a_missing_catalog_is_probed_once_for_a_subscription_worker(
    warm_env: AsyncMock,
) -> None:
    await model_option_routes._warm_native_probe_catalogs(_spec("claude-sdk", "claude-native"))

    warm_env.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_stored_catalog_is_not_probed_again(warm_env: AsyncMock) -> None:
    model_catalog_store.write_catalog("claude-native", "fp", [{"id": "claude-haiku-5-5"}])

    await model_option_routes._warm_native_probe_catalogs(_spec("claude-native"))

    warm_env.assert_not_awaited()


@pytest.mark.asyncio
async def test_workers_of_other_harnesses_are_not_probed(warm_env: AsyncMock) -> None:
    await model_option_routes._warm_native_probe_catalogs(_spec("pi", "openai-agents-sdk"))

    warm_env.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unresolvable_worker_is_skipped(
    warm_env: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(_spec: object, _harness: object) -> None:
        raise RuntimeError("no provider")

    monkeypatch.setattr(model_catalog, "resolve_model_provider", _boom)

    await model_option_routes._warm_native_probe_catalogs(_spec("claude-native"))

    warm_env.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_slow_probe_times_out_without_raising(
    warm_env: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _hang(_config: object) -> None:
        await asyncio.sleep(30)

    warm_env.side_effect = _hang
    monkeypatch.setattr(model_option_routes, "_SESSION_MODELS_WARM_TIMEOUT_S", 0.05)

    await model_option_routes._warm_native_probe_catalogs(_spec("claude-native"))


@pytest.mark.asyncio
async def test_a_failing_probe_is_swallowed(warm_env: AsyncMock) -> None:
    warm_env.side_effect = RuntimeError("probe failed")

    await model_option_routes._warm_native_probe_catalogs(_spec("claude-native"))


@pytest.mark.asyncio
async def test_antigravity_worker_catalog_is_warmed(
    warm_env: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog

    called: list[bool] = []
    monkeypatch.setattr(
        agy_catalog,
        "cached_antigravity_catalog_rows",
        lambda: called.append(True) or [{"id": "gemini-4-neon-high"}],
    )

    await model_option_routes._warm_native_probe_catalogs(_spec("antigravity-native"))

    assert called == [True]
    warm_env.assert_not_awaited()
