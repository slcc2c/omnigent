"""Persistent per-family and per-host cooldown tracker for quota-aware routing."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECONDS: float = 45 * 60.0
DEFAULT_PROBE_INTERVAL_SECONDS: float = 4 * 3600.0
COOLDOWN_ENV_VAR = "OMNIGENT_ROUTING_COOLDOWN_SECONDS"
PROBE_INTERVAL_ENV_VAR = "OMNIGENT_ROUTING_COOLDOWN_PROBE_SECONDS"
COOLDOWNS_PATH_ENV_VAR = "OMNIGENT_ROUTING_COOLDOWNS_PATH"
_MAX_RESET_HORIZON_S: float = 7 * 24 * 3600.0
_LOCAL_HOST_KEY = "local"
GLOBAL_HOST_KEY = "*"

_RATE_LIMIT_RE = re.compile(
    r"\b429\b|hit\s+your\s+limit|usage\s+limit|quota\s+exceeded"
    r"|rate[\s_-]*limit|too\s+many\s+requests|resource[\s_-]*exhausted"
    r"|out\s+of\s+extra\s+usage|weekly\s+limit|credit\s+balance"
    r"|spending\s+limit|token\s+budget\s+reached|billing\s+limit"
    r"|insufficient[\s_-]*quota",
    re.IGNORECASE,
)

_ISO_TIMESTAMP_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)

_RELATIVE_RESET_RE = re.compile(
    r"(?:resets?|try\s+again|retry[\s-]*after|available)\s+(?:in\s+)?"
    r"(?:(?P<days>\d+)\s*(?:d|day|days)\s*)?"
    r"(?:(?P<hours>\d+)\s*(?:h|hr|hrs|hour|hours)\s*)?"
    r"(?:(?P<minutes>\d+)\s*(?:m|min|mins|minute|minutes)\s*)?"
    r"(?:(?P<seconds>\d+)\s*(?:s|sec|secs|second|seconds)\b)?",
    re.IGNORECASE,
)

_MONTH_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_HUMAN_DATE_RESET_RE = re.compile(
    r"(?:resets?|available|renews?)\s+(?:on\s+)?"
    r"(?P<month>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?"
    r"|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\.?\s+(?P<day>\d{1,2})"
    r"(?:(?:,?\s+(?:at\s+)?|,\s*)(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)?)?"
    r"(?:\s*(?P<tz>utc|gmt))?",
    re.IGNORECASE,
)


def default_cooldown_seconds() -> float:
    """Return the configured cooldown TTL in seconds, defaulting to 45 minutes."""
    raw = os.environ.get(COOLDOWN_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_COOLDOWN_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_COOLDOWN_SECONDS
    return parsed if parsed > 0 else DEFAULT_COOLDOWN_SECONDS


def default_probe_interval_seconds() -> float:
    """Return the half-open re-probe interval for long cooldowns (default 4 hours)."""
    raw = os.environ.get(PROBE_INTERVAL_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_PROBE_INTERVAL_SECONDS
    return parsed if parsed > 0 else DEFAULT_PROBE_INTERVAL_SECONDS


def default_cooldowns_storage_path() -> Path | None:
    """Return the JSON persistence path for the process cooldown tracker, or ``None``."""
    explicit = os.environ.get(COOLDOWNS_PATH_ENV_VAR, "").strip()
    if explicit:
        return Path(explicit).expanduser()
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return None
    data_dir = os.environ.get("OMNIGENT_DATA_DIR", "").strip()
    base = Path(data_dir).expanduser() if data_dir else Path.home() / ".omnigent"
    return base / "routing_cooldowns.json"


def is_rate_limit_error(message: str | None, code: str | None = None) -> bool:
    """Return True when *message* or *code* indicates a rate-limit or quota failure."""
    return any(bool(text and _RATE_LIMIT_RE.search(text)) for text in (message, code))


def _parse_human_date_reset(message: str, current: float) -> float | None:
    match = _HUMAN_DATE_RESET_RE.search(message)
    if match is None:
        return None
    month = _MONTH_MAP.get(match.group("month").lower())
    if month is None:
        return None
    day = int(match.group("day"))
    hour = int(match.group("hour") or 0)
    minute = int(match.group("minute") or 0)
    ampm = (match.group("ampm") or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    tz = UTC if match.group("tz") else datetime.now().astimezone().tzinfo
    now_dt = datetime.fromtimestamp(current, tz=tz)
    for year in (now_dt.year, now_dt.year + 1):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            continue
        ts = candidate.timestamp()
        if current < ts <= current + _MAX_RESET_HORIZON_S:
            return ts
    return None


def parse_reset_timestamp(message: str, *, now: float | None = None) -> float | None:
    """Extract an explicit reset epoch timestamp from *message*, or ``None``."""
    if not message:
        return None
    current = time.time() if now is None else now
    iso_match = _ISO_TIMESTAMP_RE.search(message)
    if iso_match:
        raw = iso_match.group(1).replace(" ", "T")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            ts = dt.timestamp()
            if current < ts <= current + _MAX_RESET_HORIZON_S:
                return ts
        except ValueError:
            pass

    rel_match = _RELATIVE_RESET_RE.search(message)
    if rel_match:
        days = int(rel_match.group("days") or 0)
        hours = int(rel_match.group("hours") or 0)
        minutes = int(rel_match.group("minutes") or 0)
        seconds = int(rel_match.group("seconds") or 0)
        delta = days * 86400 + hours * 3600 + minutes * 60 + seconds
        if 0 < delta <= _MAX_RESET_HORIZON_S:
            return current + delta

    return _parse_human_date_reset(message, current)


@dataclass(frozen=True)
class CooldownEntry:
    """One active cooldown window for a ``(host, harness_family)`` pair."""

    host_key: str
    harness_family: str
    expires_at: float
    reason: str
    source: str
    tripped_at: float
    last_probe_at: float | None = None

    def remaining_seconds(self, now: float | None = None) -> float:
        current = time.time() if now is None else now
        return max(0.0, self.expires_at - current)

    def expires_at_iso(self) -> str:
        return datetime.fromtimestamp(self.expires_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "host": self.host_key,
            "harness_family": self.harness_family,
            "reason": self.reason,
            "source": self.source,
            "expires_at": self.expires_at,
            "expires_at_iso": self.expires_at_iso(),
            "remaining_seconds": round(self.remaining_seconds(now), 1),
            "tripped_at": self.tripped_at,
        }
        if self.last_probe_at is not None:
            payload["last_probe_at"] = self.last_probe_at
        return payload


class RoutingCooldownTracker:
    """Thread-safe circuit breaker keyed by ``(host, harness_family)``."""

    def __init__(self, *, storage_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], CooldownEntry] = {}
        self._storage_path: Path | None = storage_path
        if storage_path is not None:
            self._load_from_disk()

    @staticmethod
    def _host_key(host_id: str | None) -> str:
        if isinstance(host_id, str) and host_id.strip():
            return host_id.strip()
        return _LOCAL_HOST_KEY

    def _load_from_disk(self, *, now: float | None = None) -> None:
        path = self._storage_path
        if path is None or not path.is_file():
            return
        current = time.time() if now is None else now
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _logger.debug("routing_cooldown: could not read %s", path, exc_info=True)
            return
        rows = raw.get("cooldowns") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            return
        loaded: dict[tuple[str, str], CooldownEntry] = {}
        for item in rows:
            if not isinstance(item, dict):
                continue
            host = item.get("host")
            family = item.get("harness_family")
            expires_at = item.get("expires_at")
            if not isinstance(host, str) or not isinstance(family, str):
                continue
            if not isinstance(expires_at, (int, float)) or expires_at <= current:
                continue
            tripped_at = item.get("tripped_at")
            raw_probe = item.get("last_probe_at")
            loaded[(host, family)] = CooldownEntry(
                host_key=host,
                harness_family=family,
                expires_at=float(expires_at),
                reason=str(item.get("reason") or "rate limited"),
                source=str(item.get("source") or "persisted"),
                tripped_at=float(tripped_at) if isinstance(tripped_at, (int, float)) else current,
                last_probe_at=float(raw_probe) if isinstance(raw_probe, (int, float)) else None,
            )
        with self._lock:
            self._entries = loaded

    def _save_to_disk_unlocked(self, *, now: float | None = None) -> None:
        path = self._storage_path
        if path is None:
            return
        current = time.time() if now is None else now
        rows = [
            entry.to_dict(now=current)
            for entry in self._entries.values()
            if entry.expires_at > current
        ]
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps({"cooldowns": rows}, indent=2), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            _logger.debug("routing_cooldown: could not persist %s", path, exc_info=True)

    def trip(
        self,
        host_id: str | None,
        harness_family: str,
        *,
        reason: str,
        source: str = "error",
        ttl_seconds: float | None = None,
        expires_at: float | None = None,
        global_scope: bool = False,
        now: float | None = None,
    ) -> CooldownEntry:
        """Record or extend a cooldown for ``(host_id, harness_family)``."""
        current = time.time() if now is None else now
        ttl = default_cooldown_seconds() if ttl_seconds is None else ttl_seconds
        expiry = expires_at if expires_at is not None else current + max(1.0, ttl)
        host_key = GLOBAL_HOST_KEY if global_scope else self._host_key(host_id)
        entry = CooldownEntry(
            host_key=host_key,
            harness_family=harness_family,
            expires_at=expiry,
            reason=reason.strip() or "rate limited",
            source=source,
            tripped_at=current,
        )
        with self._lock:
            self._entries[(host_key, harness_family)] = entry
            self._save_to_disk_unlocked(now=current)
        _logger.info(
            "routing_cooldown: tripped host=%s family=%s until=%s source=%s",
            host_key,
            harness_family,
            entry.expires_at_iso(),
            source,
        )
        return entry

    def is_cooled_down(
        self,
        host_id: str | None,
        harness_family: str,
        *,
        allow_half_open_probe: bool = False,
        probe_interval_seconds: float | None = None,
        now: float | None = None,
    ) -> CooldownEntry | None:
        """Return an active host-specific or global cooldown for *harness_family*, or ``None``.

        When *allow_half_open_probe* is True, a long cooldown (longer than the
        probe interval) admits one half-open probe per interval so providers
        self-heal automatically without manual clearing.
        """
        current = time.time() if now is None else now
        host_key = self._host_key(host_id)
        keys = (
            [(host_key, harness_family), (GLOBAL_HOST_KEY, harness_family)]
            if host_key != GLOBAL_HOST_KEY
            else [(GLOBAL_HOST_KEY, harness_family)]
        )
        probe_interval = (
            default_probe_interval_seconds()
            if probe_interval_seconds is None
            else probe_interval_seconds
        )
        with self._lock:
            mutated = False
            for key in keys:
                entry = self._entries.get(key)
                if entry is None:
                    continue
                if entry.expires_at <= current:
                    del self._entries[key]
                    mutated = True
                    continue
                if (
                    allow_half_open_probe
                    and probe_interval > 0
                    and (entry.expires_at - entry.tripped_at) > probe_interval
                    and (current - (entry.last_probe_at or entry.tripped_at)) >= probe_interval
                ):
                    self._entries[key] = CooldownEntry(
                        host_key=entry.host_key,
                        harness_family=entry.harness_family,
                        expires_at=entry.expires_at,
                        reason=entry.reason,
                        source=entry.source,
                        tripped_at=entry.tripped_at,
                        last_probe_at=current,
                    )
                    self._save_to_disk_unlocked(now=current)
                    _logger.info(
                        "routing_cooldown: admitting half-open probe host=%s family=%s",
                        entry.host_key,
                        entry.harness_family,
                    )
                    return None
                if mutated:
                    self._save_to_disk_unlocked(now=current)
                return entry
            if mutated:
                self._save_to_disk_unlocked(now=current)
            return None

    def active_cooldowns(
        self,
        host_id: str | None = None,
        *,
        now: float | None = None,
    ) -> list[CooldownEntry]:
        """Return all non-expired cooldown entries, optionally filtered for *host_id*."""
        current = time.time() if now is None else now
        target_host = self._host_key(host_id) if host_id is not None else None
        active: list[CooldownEntry] = []
        with self._lock:
            expired_keys: list[tuple[str, str]] = []
            for key, entry in self._entries.items():
                if entry.expires_at <= current:
                    expired_keys.append(key)
                elif target_host is None or entry.host_key in (target_host, GLOBAL_HOST_KEY):
                    active.append(entry)
            for key in expired_keys:
                del self._entries[key]
            if expired_keys:
                self._save_to_disk_unlocked(now=current)
        active.sort(key=lambda item: (item.host_key, item.harness_family))
        return active

    def clear(
        self,
        host_id: str | None = None,
        harness_family: str | None = None,
    ) -> int:
        """Remove matching cooldown entries (all when both args are ``None``); return count."""
        with self._lock:
            if host_id is None and harness_family is None:
                removed = len(self._entries)
                self._entries.clear()
                if removed:
                    self._save_to_disk_unlocked()
                return removed
            target_host = self._host_key(host_id) if host_id is not None else None
            removed = 0
            for key in list(self._entries):
                h_key, fam = key
                if (target_host is None or h_key == target_host) and (
                    harness_family is None or fam == harness_family
                ):
                    del self._entries[key]
                    removed += 1
            if removed:
                self._save_to_disk_unlocked()
            return removed

    def cooled_down_for_harnesses(
        self,
        host_id: str | None,
        harnesses: Sequence[str],
        *,
        now: float | None = None,
    ) -> list[tuple[str, CooldownEntry]]:
        """Return unique ``(family, CooldownEntry)`` pairs cooled down among *harnesses*."""
        from omnigent.runner.subagent_routing import harness_family

        cooled: list[tuple[str, CooldownEntry]] = []
        seen: set[str] = set()
        for harness in harnesses:
            family = harness_family(harness)
            if family is None or family in seen:
                continue
            entry = self.is_cooled_down(host_id, family, now=now)
            if entry is not None:
                seen.add(family)
                cooled.append((family, entry))
        return cooled

    def filter_candidates(
        self,
        host_id: str | None,
        harnesses: Sequence[str],
        *,
        now: float | None = None,
    ) -> tuple[list[str], list[tuple[str, CooldownEntry]]]:
        """Exclude cooled-down harness families, failing open if all are cooled down."""
        from omnigent.runner.subagent_routing import harness_family

        kept: list[str] = []
        skipped: list[tuple[str, CooldownEntry]] = []
        seen_skipped: set[str] = set()
        for harness in harnesses:
            family = harness_family(harness)
            entry = (
                self.is_cooled_down(
                    host_id,
                    family,
                    allow_half_open_probe=True,
                    now=now,
                )
                if family is not None
                else None
            )
            if entry is not None and family is not None:
                if family not in seen_skipped:
                    seen_skipped.add(family)
                    skipped.append((family, entry))
                continue
            kept.append(harness)
        if not kept:
            # Fail open when every candidate family is cooled down.
            return list(harnesses), []
        return kept, skipped


def format_skip_note(skipped: Sequence[tuple[str, CooldownEntry]]) -> str:
    """Format skipped families as plain notes appended to a routing rationale."""
    parts = [
        f"Skipped {family} (rate-limited until {entry.expires_at_iso()})."
        for family, entry in skipped
    ]
    return " ".join(parts)


def format_cooldown_warning(cooled: Sequence[tuple[str, CooldownEntry]]) -> str:
    """Format a plain warning when routing runs on a cooled-down pinned/fail-open family."""
    parts = [
        f"Warning: {family} is currently rate-limited until {entry.expires_at_iso()} "
        "(running requested harness)."
        for family, entry in cooled
    ]
    return " ".join(parts)


_TRACKER_LOCK = threading.Lock()
_TRACKER: RoutingCooldownTracker | None = None
_TRACKER_PATH: Path | None = None


def get_routing_cooldown_tracker() -> RoutingCooldownTracker:
    """Return the process-wide :class:`RoutingCooldownTracker` singleton."""
    global _TRACKER, _TRACKER_PATH
    desired_path = default_cooldowns_storage_path()
    with _TRACKER_LOCK:
        if _TRACKER is None or desired_path != _TRACKER_PATH:
            _TRACKER = RoutingCooldownTracker(storage_path=desired_path)
            _TRACKER_PATH = desired_path
        return _TRACKER


def maybe_trip_cooldown_from_error(
    host_id: str | None,
    harness: str | None,
    *,
    message: str | None,
    code: str | None = None,
    source: str = "turn_error",
    global_scope: bool = False,
    tracker: RoutingCooldownTracker | None = None,
    now: float | None = None,
) -> CooldownEntry | None:
    """Trip a family cooldown when an error looks like a rate-limit or quota failure."""
    if not is_rate_limit_error(message, code):
        return None
    from omnigent.runner.subagent_routing import harness_family

    family = harness_family(harness)
    if family is None:
        return None
    target_tracker = tracker or get_routing_cooldown_tracker()
    expires_at = parse_reset_timestamp(message or "", now=now)
    return target_tracker.trip(
        host_id,
        family,
        reason=(message or code or "rate limited")[:240],
        source=source,
        expires_at=expires_at,
        global_scope=global_scope,
        now=now,
    )


def maybe_clear_cooldown_on_success(
    host_id: str | None,
    harness: str | None,
    *,
    tracker: RoutingCooldownTracker | None = None,
) -> int:
    """Auto-clear any active host or global cooldown once a turn succeeds on *harness*."""
    from omnigent.runner.subagent_routing import harness_family

    family = harness_family(harness)
    if family is None:
        return 0
    target_tracker = tracker or get_routing_cooldown_tracker()
    cleared = target_tracker.clear(host_id=GLOBAL_HOST_KEY, harness_family=family)
    if host_id:
        cleared += target_tracker.clear(host_id=host_id, harness_family=family)
    if cleared:
        _logger.info(
            "routing_cooldown: auto-cleared family=%s after successful turn (host=%s)",
            family,
            host_id or GLOBAL_HOST_KEY,
        )
    return cleared
