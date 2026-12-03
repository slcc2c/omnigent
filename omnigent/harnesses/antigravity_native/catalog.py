"""Persist the agy model catalog in the shared on-disk model-catalog store.

``GetAvailableModels`` only answers while an agy pane is running, so the
reader and the cold-start path write what it returns here and every other
consumer (the worker model listing, Smart Routing) replays it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

_logger = logging.getLogger(__name__)

#: Store key shared by the writer here and the listing replay.
CATALOG_HARNESS = "antigravity-native"


def antigravity_catalog_fingerprint() -> str:
    """Fingerprint keying the agy catalog, including the agy binary identity.

    :returns: A stable fingerprint string; an upgraded or missing agy changes it.
    """
    from omnigent.harnesses.antigravity_native.launch import agy_binary_path
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of

    try:
        command: str | None = agy_binary_path()
    except RuntimeError:
        command = None
    return fingerprint_of(CATALOG_HARNESS, "available-models-v1", binary_identity(command))


def catalog_rows(catalog: Mapping[str, object]) -> list[dict[str, object]]:
    """Flatten a ``GetAvailableModels`` catalog into store rows.

    Rows are keyed by the human label (``displayName``) because the raw enum
    carries no tier or family signal; the enum stays on the row for callers
    that need to send it.

    :param catalog: The unwrapped catalog: ``models`` plus ``defaultAgentModelId``.
    :returns: One row per model with an ``id``, ``model``, ``displayName``,
        ``enum`` and ``isDefault``; empty when the catalog lists no models.
    """
    models = catalog.get("models")
    if not isinstance(models, dict):
        return []
    default_enum = catalog.get("defaultAgentModelId")
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for entry in models.values():
        if not isinstance(entry, dict):
            continue
        enum = entry.get("model")
        display = entry.get("displayName")
        label = display if isinstance(display, str) and display else enum
        if not isinstance(label, str) or not label or label in seen:
            continue
        seen.add(label)
        rows.append(
            {
                "id": label,
                "model": label,
                "displayName": label,
                "enum": enum if isinstance(enum, str) else "",
                "isDefault": bool(enum) and enum == default_enum,
            }
        )
    return rows


def persist_antigravity_catalog(catalog: Mapping[str, object]) -> None:
    """Write *catalog* to the model-catalog store; never raises.

    :param catalog: The unwrapped ``GetAvailableModels`` result.
    """
    try:
        rows = catalog_rows(catalog)
        if not rows:
            return
        from omnigent.models.model_catalog_store import write_catalog

        write_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint(), rows)
    except Exception:  # a persistence failure must not break a turn
        _logger.debug("could not persist the agy model catalog", exc_info=True)


def cached_antigravity_catalog_rows() -> list[dict[str, object]]:
    """Return cached agy model rows, falling back to a live RPC probe if empty.

    Never raises; returns an empty list when neither cache nor a live agy RPC
    server can supply rows.
    """
    try:
        from omnigent.models.model_catalog_store import read_catalog

        cached = read_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint())
        if cached:
            return [dict(row) for row in cached if isinstance(row, Mapping)]
    except Exception:
        _logger.debug("could not read cached agy model catalog", exc_info=True)

    try:
        from omnigent.harnesses.antigravity_native.rpc import (
            _candidate_agy_rpc_ports,
            get_available_models,
        )

        ports = _candidate_agy_rpc_ports()
        if not ports:
            return []
        catalog = get_available_models(ports[0])
        rows = catalog_rows(catalog)
        if rows:
            persist_antigravity_catalog(catalog)
        return rows
    except Exception:
        _logger.debug("live agy model catalog probe failed", exc_info=True)
        return []
