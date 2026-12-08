"""Non-blocking plain-English summaries for pending tool and shell approval prompts."""

from __future__ import annotations

import logging
import os
from collections import OrderedDict
from typing import Any

import httpx

from omnigent.server.schemas import ElicitationRequestParams

_logger = logging.getLogger(__name__)

_SUMMARY_CACHE_MAX = 256
_MAX_INPUT_CHARS = 4000
_SUMMARY_SYSTEM_PROMPT = (
    "You summarize tool and shell approval prompts for a human reviewer. "
    "Write 1 to 2 short plain-English sentences describing what the action will do "
    "and any notable side effects (files modified, network calls, or destructive actions). "
    "No markdown, no preamble, no code fences."
)

_summary_cache: OrderedDict[str, str] = OrderedDict()


def get_cached_approval_summary(elicitation_id: str) -> str | None:
    """Return a cached plain-English summary for *elicitation_id*, or None."""
    val = _summary_cache.get(elicitation_id)
    if val is not None:
        _summary_cache.move_to_end(elicitation_id)
    return val


def cache_approval_summary(elicitation_id: str, summary: str) -> None:
    """Store *summary* in the bounded LRU cache keyed by *elicitation_id*."""
    cleaned = summary.strip()
    if not cleaned:
        return
    _summary_cache[elicitation_id] = cleaned
    _summary_cache.move_to_end(elicitation_id)
    while len(_summary_cache) > _SUMMARY_CACHE_MAX:
        _summary_cache.popitem(last=False)


def clear_approval_summary_cache() -> None:
    """Clear the in-memory approval summary cache (used in tests)."""
    _summary_cache.clear()


def extract_summarizable_approval_text(params: ElicitationRequestParams) -> str | None:
    """Extract compact text to summarize for shell/tool approvals, skipping interactive forms."""
    raw = params.model_dump(exclude_none=True)
    if raw.get("ask_user_question") is not None or raw.get("exit_plan_mode") is not None:
        return None
    if params.mode == "url":
        return None

    parts: list[str] = []
    if params.policy_name:
        parts.append(f"Policy: {params.policy_name}")
    if params.phase:
        parts.append(f"Phase: {params.phase}")
    if params.message:
        parts.append(f"Prompt: {params.message}")
    command = raw.get("command")
    if isinstance(command, str) and command.strip():
        parts.append(f"Command:\n{command.strip()}")
    cwd = raw.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        parts.append(f"Working directory: {cwd.strip()}")
    if params.content_preview and params.content_preview.strip():
        parts.append(f"Payload:\n{params.content_preview.strip()}")

    combined = "\n".join(parts).strip()
    if not combined:
        return None
    return combined[:_MAX_INPUT_CHARS]


async def summarize_approval_async(
    params: ElicitationRequestParams,
    *,
    timeout_s: float = 3.0,
) -> str | None:
    """Call the configured fast-model endpoint to produce a 1-2 sentence approval summary."""
    base_url = os.environ.get("OMNIGENT_APPROVAL_SUMMARY_BASE_URL", "").strip().rstrip("/")
    model = os.environ.get("OMNIGENT_APPROVAL_SUMMARY_MODEL", "").strip()
    if not base_url or not model:
        return None

    prompt_text = extract_summarizable_approval_text(params)
    if not prompt_text:
        return None

    api_key = os.environ.get("OMNIGENT_APPROVAL_SUMMARY_API_KEY", "").strip()
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    endpoint = (
        base_url
        if base_url.endswith("/chat/completions")
        else f"{base_url}/chat/completions"
    )
    payload: dict[str, Any] = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": prompt_text},
        ],
    }

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            response = await client.post(endpoint, headers=headers, json=payload)
            response.raise_for_status()
            body = response.json()
    except (httpx.HTTPError, ValueError, OSError) as exc:
        _logger.debug("Approval summary request skipped/failed: %s", exc)
        return None

    choices = body.get("choices") if isinstance(body, dict) else None
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        return None
    summary = " ".join(content.strip().split())
    return summary or None
