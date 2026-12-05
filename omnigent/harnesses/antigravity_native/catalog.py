"""Persist the agy model catalog in the shared on-disk model-catalog store.

``GetAvailableModels`` only answers while an agy pane is running, so the
reader and the cold-start path write what it returns here and every other
consumer (the worker model listing, Smart Routing) replays it.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Mapping

_logger = logging.getLogger(__name__)

#: Store key shared by the writer here and the listing replay.
CATALOG_HARNESS = "antigravity-native"


def antigravity_catalog_fingerprint() -> str:
    """Fingerprint keying the agy RPC catalog, including the agy binary identity.

    :returns: A stable fingerprint string; an upgraded or missing agy changes it.
    """
    from omnigent.harnesses.antigravity_native.launch import agy_binary_path
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of

    try:
        command: str | None = agy_binary_path()
    except RuntimeError:
        command = None
    return fingerprint_of(CATALOG_HARNESS, "available-models-v2", binary_identity(command))


def antigravity_cli_catalog_fingerprint() -> str:
    """Fingerprint keying the slug-based ``agy models`` CLI catalog.

    Kept separate from :func:`antigravity_catalog_fingerprint` so live RPC
    ``persist_antigravity_catalog`` writes cannot overwrite CLI slugs with
    display names.
    """
    from omnigent.harnesses.antigravity_native.launch import agy_binary_path
    from omnigent.models.model_catalog_store import binary_identity, fingerprint_of

    try:
        command: str | None = agy_binary_path()
    except RuntimeError:
        command = None
    return fingerprint_of(CATALOG_HARNESS, "cli-models-v1", binary_identity(command))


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


_CLI_ROW_SPLIT = re.compile(r"(?:\t+|\s{2,})")


def parse_agy_models_cli_output(output: str) -> list[dict[str, object]]:
    """Parse ``agy models`` stdout into model-catalog store rows.

    Strips terminal spinner prefixes separated by carriage returns and skips
    non-tabular lines. Rows use the CLI slug as ``id`` and ``model`` so values
    satisfy Omnigent's ``model_override`` identifier validation, while keeping
    the human label in ``displayName`` for picker UIs.
    """
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for raw_line in output.splitlines():
        line = raw_line.split("\r")[-1].strip()
        if not line:
            continue
        parts = _CLI_ROW_SPLIT.split(line, maxsplit=1)
        if len(parts) != 2:
            continue
        slug, display_name = parts[0].strip(), parts[1].strip()
        if not slug or not display_name or " " in slug or slug in seen:
            continue
        seen.add(slug)
        rows.append(
            {
                "id": slug,
                "model": slug,
                "displayName": display_name,
                "cliSlug": slug,
                "enum": "",
                "isDefault": False,
            }
        )
    return rows


def _probe_agy_models_cli(timeout_s: float = 15.0) -> list[dict[str, object]]:
    """Run ``agy models`` to populate a cold-boot catalog; never raises."""
    try:
        from omnigent.harnesses.antigravity_native.launch import agy_binary_path

        result = subprocess.run(
            [agy_binary_path(), "models"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if result.returncode != 0:
            return []
        return parse_agy_models_cli_output(result.stdout)
    except Exception:
        _logger.debug("agy models CLI probe failed", exc_info=True)
        return []


def resolve_agy_cli_model_slug(model: str | None) -> str | None:
    """Translate a cached display name to its ``agy --model`` CLI slug.

    Reads only the on-disk catalog store (never spawns a subprocess) and
    returns *model* unchanged when no matching ``cliSlug`` is cached.
    """
    if not model:
        return model
    try:
        from omnigent.models.model_catalog_store import read_catalog

        lowered = model.lower()
        for fingerprint in (
            antigravity_cli_catalog_fingerprint(),
            antigravity_catalog_fingerprint(),
        ):
            cached = read_catalog(CATALOG_HARNESS, fingerprint)
            if not cached:
                continue
            for row in cached:
                if not isinstance(row, Mapping):
                    continue
                slug = row.get("cliSlug")
                if not isinstance(slug, str) or not slug:
                    continue
                for key in ("displayName", "id", "model"):
                    val = row.get(key)
                    if isinstance(val, str) and val.lower() == lowered:
                        return slug
    except Exception:
        _logger.debug("could not resolve agy CLI slug for %r", model, exc_info=True)
    return model


def resolve_agy_display_name(model: str | None) -> str | None:
    """Translate a cached ``agy`` CLI slug to its human ``displayName``.

    Reads only the on-disk catalog store (never spawns a subprocess) and
    returns *model* unchanged when no matching ``displayName`` is cached.
    """
    if not model:
        return model
    try:
        from omnigent.models.model_catalog_store import read_catalog

        lowered = model.lower()
        for fingerprint in (
            antigravity_cli_catalog_fingerprint(),
            antigravity_catalog_fingerprint(),
        ):
            cached = read_catalog(CATALOG_HARNESS, fingerprint)
            if not cached:
                continue
            for row in cached:
                if not isinstance(row, Mapping):
                    continue
                display = row.get("displayName")
                if not isinstance(display, str) or not display:
                    continue
                for key in ("cliSlug", "id", "model", "displayName"):
                    val = row.get(key)
                    if isinstance(val, str) and val.lower() == lowered:
                        return display
    except Exception:
        _logger.debug("could not resolve agy display name for %r", model, exc_info=True)
    return model


def cached_antigravity_catalog_rows(*, filter_quota: bool = True) -> list[dict[str, object]]:
    """Return cached agy model rows, preferring the slug-keyed CLI catalog.

    Checks the isolated ``cli-models-v1`` store first, then probes
    ``agy models`` and caches it there so live RPC ``persist_antigravity_catalog``
    writes never overwrite CLI slugs with display names. Falls back to the RPC
    store and live RPC only when CLI discovery yields no rows.
    """
    rows: list[dict[str, object]] = []
    try:
        from omnigent.models.model_catalog_store import read_catalog

        cached_cli = read_catalog(CATALOG_HARNESS, antigravity_cli_catalog_fingerprint())
        if cached_cli:
            rows = [dict(row) for row in cached_cli if isinstance(row, Mapping)]
    except Exception:
        _logger.debug("could not read cached agy CLI model catalog", exc_info=True)

    if not rows:
        rows = _probe_agy_models_cli()
        if rows:
            try:
                from omnigent.models.model_catalog_store import write_catalog

                write_catalog(CATALOG_HARNESS, antigravity_cli_catalog_fingerprint(), rows)
            except Exception:
                _logger.debug("could not persist CLI-probed agy catalog", exc_info=True)

    if not rows:
        try:
            from omnigent.models.model_catalog_store import read_catalog

            cached_rpc = read_catalog(CATALOG_HARNESS, antigravity_catalog_fingerprint())
            if cached_rpc:
                rows = [dict(row) for row in cached_rpc if isinstance(row, Mapping)]
        except Exception:
            _logger.debug("could not read cached agy RPC model catalog", exc_info=True)

    if not rows:
        try:
            from omnigent.harnesses.antigravity_native.rpc import (
                _candidate_agy_rpc_ports,
                get_available_models,
            )

            ports = _candidate_agy_rpc_ports()
            if ports:
                catalog = get_available_models(ports[0])
                rows = catalog_rows(catalog)
                if rows:
                    persist_antigravity_catalog(catalog)
        except Exception:
            _logger.debug("live agy model catalog probe failed", exc_info=True)

    if filter_quota and rows:
        try:
            from omnigent.harnesses.antigravity_native.rpc import (
                filter_exhausted_models_by_quota,
                get_cached_quota_summary,
            )

            quota = get_cached_quota_summary()
            if quota:
                ids = [str(row.get("id") or "") for row in rows]
                allowed = set(filter_exhausted_models_by_quota(ids, quota))
                rows = [row for row in rows if str(row.get("id") or "") in allowed]
        except Exception:
            _logger.debug("agy quota filtering failed; keeping unfiltered rows", exc_info=True)
    return rows
