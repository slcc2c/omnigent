"""The agy model catalog is flattened and persisted for other consumers to replay."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.harnesses.antigravity_native.catalog import (
    CATALOG_HARNESS,
    antigravity_catalog_fingerprint,
    catalog_rows,
    persist_antigravity_catalog,
)
from omnigent.models import model_catalog_store

_CATALOG = {
    "models": {
        "m20": {"model": "MODEL_PLACEHOLDER_M20", "displayName": "Gemini Flash"},
        "m132": {"model": "MODEL_PLACEHOLDER_M132", "displayName": "Gemini Pro"},
        "dup": {"model": "MODEL_PLACEHOLDER_M133", "displayName": "Gemini Pro"},
        "bare": {"model": "MODEL_PLACEHOLDER_M7"},
        "junk": "not-a-model",
    },
    "defaultAgentModelId": "MODEL_PLACEHOLDER_M132",
}


def test_rows_use_the_display_name_and_keep_the_enum() -> None:
    rows = catalog_rows(_CATALOG)

    assert [row["id"] for row in rows] == ["Gemini Flash", "Gemini Pro", "MODEL_PLACEHOLDER_M7"]
    pro = rows[1]
    assert pro["enum"] == "MODEL_PLACEHOLDER_M132"
    assert pro["isDefault"] is True
    assert rows[0]["isDefault"] is False


@pytest.mark.parametrize("catalog", [{}, {"models": []}, {"models": {}}])
def test_a_catalog_without_models_yields_no_rows(catalog: dict[str, object]) -> None:
    assert catalog_rows(catalog) == []


def test_persist_writes_rows_the_store_can_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))

    persist_antigravity_catalog(_CATALOG)

    stored = model_catalog_store.read_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint())
    assert stored is not None
    assert [row["id"] for row in stored] == [
        "Gemini Flash",
        "Gemini Pro",
        "MODEL_PLACEHOLDER_M7",
    ]


def test_persist_skips_an_empty_catalog(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))

    persist_antigravity_catalog({"models": {}})

    assert (
        model_catalog_store.read_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint())
        is None
    )


def test_cached_antigravity_catalog_rows_replays_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(agy_catalog, "_probe_agy_models_cli", list)
    persist_antigravity_catalog(_CATALOG)

    rows = agy_catalog.cached_antigravity_catalog_rows(filter_quota=False)
    assert [row["id"] for row in rows] == ["Gemini Flash", "Gemini Pro", "MODEL_PLACEHOLDER_M7"]


def test_cached_antigravity_catalog_rows_falls_back_to_live_rpc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog
    from omnigent.harnesses.antigravity_native import rpc

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(agy_catalog, "_probe_agy_models_cli", list)
    monkeypatch.setattr(rpc, "_candidate_agy_rpc_ports", lambda: [52548])
    monkeypatch.setattr(rpc, "get_available_models", lambda _port: _CATALOG)

    rows = agy_catalog.cached_antigravity_catalog_rows(filter_quota=False)
    assert [row["id"] for row in rows] == ["Gemini Flash", "Gemini Pro", "MODEL_PLACEHOLDER_M7"]
    # Live probe persists for subsequent offline replays.
    stored = model_catalog_store.read_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint())
    assert stored is not None and len(stored) == 3


def test_parse_agy_models_cli_output_strips_spinner_and_deduplicates() -> None:
    from omnigent.harnesses.antigravity_native.catalog import parse_agy_models_cli_output

    raw = (
        "\r⠋ Fetching available models...\r"
        "gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)\n"
        "\n"
        "gemini-4-neon-high             Gemini 4 Neon (High)\n"
        "gemini-4-neon-high             Gemini 4 Neon (High Duplicate)\n"
        "gemini-pro-orchestrator-neon   Orchestrator (Neon)\n"
        "not-a-tabular-row\n"
    )
    rows = parse_agy_models_cli_output(raw)
    assert [row["id"] for row in rows] == [
        "gemini-4-hydrogen-medium",
        "gemini-4-neon-high",
        "gemini-pro-orchestrator-neon",
    ]
    assert [row["displayName"] for row in rows] == [
        "Gemini 4 Hydrogen (Medium)",
        "Gemini 4 Neon (High)",
        "Orchestrator (Neon)",
    ]
    assert [row["cliSlug"] for row in rows] == [
        "gemini-4-hydrogen-medium",
        "gemini-4-neon-high",
        "gemini-pro-orchestrator-neon",
    ]


def test_cached_antigravity_catalog_rows_falls_back_to_cli_and_persists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog
    from omnigent.harnesses.antigravity_native import rpc

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(rpc, "_candidate_agy_rpc_ports", list)
    cli_rows = agy_catalog.parse_agy_models_cli_output(
        "gemini-4-hydrogen-low  Gemini 4 Hydrogen (Low)\n"
        "gemini-4-neon-high     Gemini 4 Neon (High)\n"
    )
    monkeypatch.setattr(agy_catalog, "_probe_agy_models_cli", lambda: cli_rows)

    rows = agy_catalog.cached_antigravity_catalog_rows(filter_quota=False)
    assert [row["id"] for row in rows] == ["gemini-4-hydrogen-low", "gemini-4-neon-high"]
    assert [row["displayName"] for row in rows] == [
        "Gemini 4 Hydrogen (Low)",
        "Gemini 4 Neon (High)",
    ]
    stored = model_catalog_store.read_catalog(
        CATALOG_HARNESS, agy_catalog.antigravity_cli_catalog_fingerprint()
    )
    assert stored is not None and len(stored) == 2


def test_persist_rpc_catalog_does_not_clobber_cli_slug_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    cli_rows = agy_catalog.parse_agy_models_cli_output(
        "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
        "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
    )
    monkeypatch.setattr(agy_catalog, "_probe_agy_models_cli", lambda: cli_rows)

    first = agy_catalog.cached_antigravity_catalog_rows(filter_quota=False)
    assert [row["id"] for row in first] == ["gemini-4-hydrogen-low", "gemini-4-carbon-high"]

    # Live RPC pane persists display-name rows under available-models-v2.
    persist_antigravity_catalog(_CATALOG)

    # Subsequent reads still return the slug-keyed CLI catalog without re-probing.
    monkeypatch.setattr(agy_catalog, "_probe_agy_models_cli", list)
    second = agy_catalog.cached_antigravity_catalog_rows(filter_quota=False)
    assert [row["id"] for row in second] == ["gemini-4-hydrogen-low", "gemini-4-carbon-high"]


def test_resolve_agy_cli_model_slug_maps_cached_display_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    rows = agy_catalog.parse_agy_models_cli_output("gemini-4-neon-high  Gemini 4 Neon (High)\n")
    model_catalog_store.write_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint(), rows)

    assert agy_catalog.resolve_agy_cli_model_slug("Gemini 4 Neon (High)") == "gemini-4-neon-high"
    assert agy_catalog.resolve_agy_cli_model_slug("gemini 4 neon (high)") == "gemini-4-neon-high"
    assert agy_catalog.resolve_agy_cli_model_slug("gemini-4-neon-high") == "gemini-4-neon-high"
    assert agy_catalog.resolve_agy_cli_model_slug(None) is None


def test_parse_agy_models_cli_output_handles_tab_delimited_piped_rows() -> None:
    from omnigent.harnesses.antigravity_native.catalog import parse_agy_models_cli_output

    raw = (
        "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
    )
    rows = parse_agy_models_cli_output(raw)
    assert [row["id"] for row in rows] == [
        "gemini-4-hydrogen-low",
        "gemini-4-neon-high",
        "gemini-pro-orchestrator-neon",
    ]
    assert [row["displayName"] for row in rows] == [
        "Gemini 4 Hydrogen (Low)",
        "Gemini 4 Neon (High)",
        "Orchestrator (Neon)",
    ]
    assert [row["cliSlug"] for row in rows] == [
        "gemini-4-hydrogen-low",
        "gemini-4-neon-high",
        "gemini-pro-orchestrator-neon",
    ]


def test_resolve_agy_display_name_maps_cached_cli_slug(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native import catalog as agy_catalog

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    rows = agy_catalog.parse_agy_models_cli_output(
        "gemini-pro-orchestrator-neon\tOrchestrator (Neon)\n"
        "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
    )
    model_catalog_store.write_catalog(
        CATALOG_HARNESS, agy_catalog.antigravity_cli_catalog_fingerprint(), rows
    )

    assert (
        agy_catalog.resolve_agy_display_name("gemini-pro-orchestrator-neon")
        == "Orchestrator (Neon)"
    )
    assert agy_catalog.resolve_agy_display_name("gemini-4-carbon-high") == "Gemini 4 Carbon (High)"
    assert agy_catalog.resolve_agy_display_name("unknown-model") == "unknown-model"
    assert agy_catalog.resolve_agy_display_name(None) is None


def test_seed_isolated_agy_home_writes_and_clears_instructions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.antigravity_native.bridge import (
        agy_gemini_dir,
        seed_isolated_agy_home,
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    bridge_dir = tmp_path / "bridge"
    seed_isolated_agy_home(bridge_dir, instructions="  Follow repo tests.  ")
    gemini_md = agy_gemini_dir(bridge_dir) / "GEMINI.md"
    assert gemini_md.read_text(encoding="utf-8") == "Follow repo tests.\n"

    seed_isolated_agy_home(bridge_dir, instructions=None)
    assert not gemini_md.exists()
