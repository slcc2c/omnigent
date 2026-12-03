"""A child session routes against its parent's host when it has none of its own."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.server.routes._sessions.orchestration import (
    _session_routing_host,
    _spawn_gateway_backed,
)


class _HostStore:
    """Host store stub returning a marker per host id and recording lookups."""

    def __init__(self) -> None:
        self.looked_up: list[str] = []

    def get_host(self, host_id: str) -> object:
        self.looked_up.append(host_id)
        return SimpleNamespace(host_id=host_id)


@pytest.mark.asyncio
async def test_child_without_a_host_reads_its_parents_host() -> None:
    store = _HostStore()
    child = SimpleNamespace(id="child", host_id=None)
    parent = SimpleNamespace(id="parent", host_id="host_parent")

    host = await _session_routing_host(child, store, parent)  # type: ignore[arg-type]

    assert host is not None
    assert host.host_id == "host_parent"
    assert store.looked_up == ["host_parent"]


@pytest.mark.asyncio
async def test_a_session_with_its_own_host_ignores_the_parent() -> None:
    store = _HostStore()
    child = SimpleNamespace(id="child", host_id="host_child")
    parent = SimpleNamespace(id="parent", host_id="host_parent")

    host = await _session_routing_host(child, store, parent)  # type: ignore[arg-type]

    assert host is not None
    assert host.host_id == "host_child"


@pytest.mark.asyncio
async def test_no_host_anywhere_reads_as_unknown() -> None:
    store = _HostStore()
    child = SimpleNamespace(id="child", host_id=None)

    assert await _session_routing_host(child, store) is None  # type: ignore[arg-type]
    assert await _session_routing_host(child, store, SimpleNamespace(host_id=None)) is None  # type: ignore[arg-type]
    assert store.looked_up == []


@pytest.mark.asyncio
async def test_spawn_gateway_check_passes_the_parent_host_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The in-harness spawn gate reads the same host the child create does."""
    store = _HostStore()
    seen: list[Any] = []

    def _fake_backed(host: Any, harnesses: Any) -> bool:
        seen.append(host)
        return False

    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._gateway_backed", _fake_backed
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(host_store=store)))
    child = SimpleNamespace(id="child", host_id=None)
    parent = SimpleNamespace(id="parent", host_id="host_parent")

    backed = await _spawn_gateway_backed(request, child, ("codex-native",), parent)  # type: ignore[arg-type]

    assert backed is False
    assert seen[0].host_id == "host_parent"
