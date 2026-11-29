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
