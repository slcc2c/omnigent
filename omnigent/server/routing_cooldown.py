"""In-memory per-(host, harness_family) cooldown tracker for quota-aware routing."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

_logger = logging.getLogger(__name__)

DEFAULT_COOLDOWN_SECONDS: float = 45 * 60.0
COOLDOWN_ENV_VAR = "OMNIGENT_ROUTING_COOLDOWN_SECONDS"
_MAX_RESET_HORIZON_S: float = 24 * 3600.0
_LOCAL_HOST_KEY = "local"

_RATE_LIMIT_RE = re.compile(
    r"\b429\b|hit\s+your\s+limit|usage\s+limit|quota\s+exceeded"
    r"|rate[\s_-]*limit|too\s+many\s+requests|resource[\s_-]*exhausted",
    re.IGNORECASE,
)

_ISO_TIMESTAMP_RE = re.compile(
    r"\b(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\b"
)

_RELATIVE_RESET_RE = re.compile(
    r"(?:resets?|try\s+again|retry[\s-]*after|available)\s+(?:in\s+)?"
    r"(?:(?P<hours>\d+)\s*(?:h|hr|hrs|hour|hours)\s*)?"
    r"(?:(?P<minutes>\d+)\s*(?:m|min|mins|minute|minutes)\s*)?"
    r"(?:(?P<seconds>\d+)\s*(?:s|sec|secs|second|seconds)\b)?",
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


def is_rate_limit_error(message: str | None, code: str | None = None) -> bool:
    """Return True when *message* or *code* indicates a rate-limit or quota failure."""
    return any(bool(text and _RATE_LIMIT_RE.search(text)) for text in (message, code))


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
        hours = int(rel_match.group("hours") or 0)
        minutes = int(rel_match.group("minutes") or 0)
        seconds = int(rel_match.group("seconds") or 0)
        delta = hours * 3600 + minutes * 60 + seconds
        if 0 < delta <= _MAX_RESET_HORIZON_S:
            return current + delta
    return None


@dataclass(frozen=True)
class CooldownEntry:
    """One active cooldown window for a ``(host, harness_family)`` pair."""

    host_key: str
    harness_family: str
    expires_at: float
    reason: str
    source: str
    tripped_at: float

    def remaining_seconds(self, now: float | None = None) -> float:
        current = time.time() if now is None else now
        return max(0.0, self.expires_at - current)

    def expires_at_iso(self) -> str:
        return datetime.fromtimestamp(self.expires_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        return {
            "host": self.host_key,
            "harness_family": self.harness_family,
            "reason": self.reason,
            "source": self.source,
            "expires_at": self.expires_at,
            "expires_at_iso": self.expires_at_iso(),
            "remaining_seconds": round(self.remaining_seconds(now), 1),
        }


class RoutingCooldownTracker:
    """Thread-safe in-memory circuit breaker keyed by ``(host, harness_family)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str], CooldownEntry] = {}

    @staticmethod
    def _host_key(host_id: str | None) -> str:
        return host_id.strip() if isinstance(host_id, str) and host_id.strip() else _LOCAL_HOST_KEY

    def trip(
        self,
        host_id: str | None,
        harness_family: str,
        *,
        reason: str,
        source: str = "error",
        ttl_seconds: float | None = None,
        expires_at: float | None = None,
        now: float | None = None,
    ) -> CooldownEntry:
        """Record or extend a cooldown for ``(host_id, harness_family)``."""
        current = time.time() if now is None else now
        ttl = default_cooldown_seconds() if ttl_seconds is None else ttl_seconds
        expiry = expires_at if expires_at is not None else current + max(1.0, ttl)
        host_key = self._host_key(host_id)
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
        now: float | None = None,
    ) -> CooldownEntry | None:
        """Return the active cooldown entry for ``(host_id, harness_family)``, or ``None``."""
        current = time.time() if now is None else now
        key = (self._host_key(host_id), harness_family)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= current:
                del self._entries[key]
                return None
            return entry

    def active_cooldowns(
        self,
        host_id: str | None = None,
        *,
        now: float | None = None,
    ) -> list[CooldownEntry]:
        """Return all non-expired cooldown entries, optionally filtered by *host_id*."""
        current = time.time() if now is None else now
        target_host = self._host_key(host_id) if host_id is not None else None
        active: list[CooldownEntry] = []
        with self._lock:
            expired_keys: list[tuple[str, str]] = []
            for key, entry in self._entries.items():
                if entry.expires_at <= current:
                    expired_keys.append(key)
                elif target_host is None or entry.host_key == target_host:
                    active.append(entry)
            for key in expired_keys:
                del self._entries[key]
        active.sort(key=lambda item: (item.host_key, item.harness_family))
        return active

    def clear(
        self,
        host_id: str | None = None,
        harness_family: str | None = None,
    ) -> None:
        """Remove matching cooldown entries (all entries when both args are ``None``)."""
        with self._lock:
            if host_id is None and harness_family is None:
                self._entries.clear()
                return
            target_host = self._host_key(host_id) if host_id is not None else None
            for key in list(self._entries):
                h_key, fam = key
                if (target_host is None or h_key == target_host) and (
                    harness_family is None or fam == harness_family
                ):
                    del self._entries[key]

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
            entry = self.is_cooled_down(host_id, family, now=now) if family is not None else None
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


_TRACKER = RoutingCooldownTracker()


def get_routing_cooldown_tracker() -> RoutingCooldownTracker:
    """Return the process-wide :class:`RoutingCooldownTracker` singleton."""
    return _TRACKER


def maybe_trip_cooldown_from_error(
    host_id: str | None,
    harness: str | None,
    *,
    message: str | None,
    code: str | None = None,
    source: str = "turn_error",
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
        now=now,
    )
