"""Entries in a session's journal, and the rules every write follows.

A session's journal is an append-only record of what its agent plans and how
the work goes. Each entry has a kind:

* ``plan``: the workflow graph the session follows. The newest one is the
  session's current plan; its version is its place among the session's plans.
* ``status``: where one plan step stands, ``started``, ``done``,
  ``needs_input`` (waiting for the user) or ``failed``. The newest status for a
  step is its current one.
* ``note``: Markdown the agent keeps for itself and for people, first line
  first.
* ``dispatch``, ``dispatch_result`` and ``plan_status``: written by Omnigent,
  not by agents.

The normalizers here check an entry's fields and return the content to store.
The journal store runs them on every append, so every write path applies them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

JOURNAL_KINDS: tuple[str, ...] = (
    "status",
    "note",
    "dispatch",
    "dispatch_result",
    "plan",
    "plan_status",
)
# The kinds an agent writes through its tools; Omnigent writes the rest.
AGENT_KINDS: frozenset[str] = frozenset({"status", "note", "plan"})

STEP_STATUSES: tuple[str, ...] = ("started", "done", "needs_input", "failed")
STEP_KINDS: tuple[str, ...] = ("agent", "check", "gate", "subworkflow")
DISPLAY_POLICIES: tuple[str, ...] = ("none", "daytime_wake", "defer_if_asleep")
WORKTREE_MODES: tuple[str, ...] = ("none", "create", "reuse")
ON_FAIL_MAX_ATTEMPTS = 10
# A step ID is short and stable, e.g. "propose"; it is stored in a column.
STEP_ID_MAX_CHARS = 64
_STEP_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
NOTE_BODY_MAX_BYTES = 4096
PLAN_MAX_STEPS = 100
PLAN_MAX_RAW_BYTES = 32 * 1024
# A plan's name says its goal in a few words, e.g. "Cut GET /orders p95 by 20%". A
# saved workflow's name, which a run's plan takes, is stored in a VARCHAR(80) column.
PLAN_NAME_MAX_CHARS = 80
# A workflow planning chat's proposal carries the description Save plan stores with it.
PLAN_DESCRIPTION_MAX_CHARS = 2000
PLAN_SOURCES: tuple[str, ...] = ("agent", "workflow")
# Names the write that appended an entry, e.g. "tool:<tool call ID>".
IDEMPOTENCY_KEY_MAX_CHARS = 128
# One page of a journal read; the agent's tool reads at most 100 entries at a time.
JOURNAL_PAGE_MAX = 1000
# A session's journal holds at most this many entries, run boundaries included.
JOURNAL_MAX_ENTRIES = 10_000


class InvalidJournalEntryError(ValueError):
    """An entry's fields fail validation; the message says which and why."""


class JournalEntryTooLargeError(InvalidJournalEntryError):
    """An entry is over a size limit: a kind's raw limit, or the stored-content limit.

    :param what: What is too large, e.g. ``"body"``.
    :param size: Its size, in bytes.
    :param limit: The limit, in bytes.
    """

    def __init__(self, what: str, size: int, limit: int) -> None:
        super().__init__(
            f"{what} is {size} bytes, over the {limit}-byte limit; write the detail to a "
            "file and reference it"
        )
        self.size = size
        self.limit = limit


class JournalFullError(InvalidJournalEntryError):
    """The session's journal already holds :data:`JOURNAL_MAX_ENTRIES` entries."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the session's journal holds at most {limit} entries")
        self.limit = limit


class StepNotReadyError(InvalidJournalEntryError):
    """A step can't take a status yet: steps it depends on aren't done.

    :param step: The step, e.g. ``"ls-video"``.
    :param waiting: The steps it depends on that aren't done, in plan order.
    """

    def __init__(self, step: str, waiting: list[str]) -> None:
        super().__init__(
            f"{step} waits on {', '.join(waiting)}, not done yet. Write done on each "
            "first, citing the step that covered it if another one did, or replan "
            "without it if it's no longer needed"
        )
        self.step = step
        self.waiting = waiting


@dataclass(frozen=True)
class JournalEntry:
    """One entry in a session's journal.

    :param id: Entry ID, a bare 32-character hex UUID.
    :param conversation_id: The session whose journal holds the entry.
    :param position: Its place in the journal: 0, 1, 2, …
    :param created_at: Unix epoch seconds when it was appended.
    :param kind: One of :data:`JOURNAL_KINDS`, e.g. ``"status"``.
    :param step: The plan step it is about, e.g. ``"propose"``, or ``None``.
    :param scheduled_task_run_id: The automation run the session was serving
        when it was appended, or ``None``.
    :param content: The kind's fields, e.g. ``{"status": "done", "text": "PR merged"}``.
    :param workflow_id: The saved workflow the entry was written under: set on
        the plan that starts a run of it, and on the statuses and notes written
        while that plan is current. ``None`` outside saved workflows.
    """

    id: str
    conversation_id: str
    position: int
    created_at: int
    kind: str
    step: str | None
    scheduled_task_run_id: str | None
    content: dict[str, Any]
    workflow_id: str | None = None


@dataclass(frozen=True)
class JournalAppend:
    """The result of an append.

    :param entry: The entry now in the journal.
    :param created: ``False`` when an earlier attempt of the same write had
        already appended *entry*.
    """

    entry: JournalEntry
    created: bool


@dataclass(frozen=True)
class JournalPage:
    """One page of a session's journal, in the order requested.

    :param entries: The entries on this page.
    :param has_more: Whether more entries follow in the same order.
    """

    entries: list[JournalEntry]
    has_more: bool


@dataclass(frozen=True)
class WorkflowRunPage:
    """One page of a saved workflow's runs, newest first.

    :param plans: Each run's starting plan: the plan entry that named the workflow.
    :param next_cursor: Pass it back for the next page; ``None`` on the last one.
    """

    plans: list[JournalEntry]
    next_cursor: str | None


def _text(name: str, value: object) -> str:
    """Check *value* is valid Unicode text and return it."""
    if not isinstance(value, str):
        raise InvalidJournalEntryError(f"{name} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:  # e.g. an unpaired surrogate from raw JSON
        raise InvalidJournalEntryError(f"{name} must be valid Unicode text") from exc
    return value


def _line(name: str, value: object, max_chars: int | None = None) -> str:
    """Collapse a one-line value's whitespace, and bound its length given *max_chars*."""
    collapsed = " ".join(_text(name, value).split())
    if not collapsed:
        raise InvalidJournalEntryError(f"{name} must not be empty")
    if max_chars is not None and len(collapsed) > max_chars:
        raise InvalidJournalEntryError(f"{name} must be at most {max_chars} characters")
    return collapsed


def normalize_description(description: object) -> str:
    """Check a workflow's description and return it trimmed.

    :param description: Non-empty text of at most :data:`PLAN_DESCRIPTION_MAX_CHARS`
        characters; it may span lines.
    :raises InvalidJournalEntryError: If it is empty, too long or not text.
    """
    text = _text("description", description).strip()
    if not text:
        raise InvalidJournalEntryError("description must not be empty")
    if len(text) > PLAN_DESCRIPTION_MAX_CHARS:
        raise InvalidJournalEntryError(
            f"description must be at most {PLAN_DESCRIPTION_MAX_CHARS} characters"
        )
    return text


def normalize_step_id(step: object) -> str:
    """Check a step ID and return it.

    :param step: e.g. ``"propose"``: lowercase letters, digits, ``-`` and ``_``,
        starting with a letter or digit, at most :data:`STEP_ID_MAX_CHARS`.
    :raises InvalidJournalEntryError: If it doesn't match that form.
    """
    value = _text("step", step).strip()
    if not _STEP_ID.fullmatch(value):
        raise InvalidJournalEntryError(
            f"step must be a short ID like 'propose': lowercase letters, digits, '-' and "
            f"'_', starting with a letter or digit, at most {STEP_ID_MAX_CHARS} characters"
        )
    return value


def normalize_status(status: object, *, text: object = None) -> dict[str, Any]:
    """Check a step status and return its content.

    :param status: One of :data:`STEP_STATUSES`.
    :param text: Why, on one line; required except for ``started``.
    :returns: ``{"status": …, "text": … | None}``.
    :raises InvalidJournalEntryError: If a field is invalid.
    """
    if status not in STEP_STATUSES:
        raise InvalidJournalEntryError(f"status must be one of {', '.join(STEP_STATUSES)}")
    if text is None or (isinstance(text, str) and not text.strip()):
        if status != "started":
            raise InvalidJournalEntryError(f"text is required for a {status} status")
        text = None
    else:
        text = _line("text", text)
    return {"status": status, "text": text}


def normalize_note(body: object) -> dict[str, Any]:
    """Check a note and return its content.

    :param body: Markdown whose first line is the summary, at most
        :data:`NOTE_BODY_MAX_BYTES` UTF-8 bytes.
    :returns: ``{"body": …}``, without surrounding blank space.
    :raises InvalidJournalEntryError: If it is empty or too large.
    """
    value = _text("body", body).strip()
    if not value:
        raise InvalidJournalEntryError("body must not be empty")
    size = len(value.encode("utf-8"))
    if size > NOTE_BODY_MAX_BYTES:
        raise JournalEntryTooLargeError("body", size, NOTE_BODY_MAX_BYTES)
    return {"body": value}


def _optional_str_list(raw: object, where: str) -> list[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, str):
        raise InvalidJournalEntryError(f"{where} must be a list of strings")
    items = [_text(f"{where}[{i}]", item).strip() for i, item in enumerate(raw)]
    if any(not item for item in items):
        raise InvalidJournalEntryError(f"{where} entries must not be empty")
    return items


def _normalize_check_spec(raw: object, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"{where} must be an object")
    allowed = {
        "host",
        "commands",
        "cwd",
        "timeout_s",
        "env",
        "protected_paths",
        "artifacts",
        "display_policy",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    commands = _optional_str_list(raw.get("commands"), f"{where}.commands")
    if not commands:
        raise InvalidJournalEntryError(f"{where}.commands must not be empty")
    out: dict[str, Any] = {"commands": commands}
    if (host := raw.get("host")) is not None:
        out["host"] = _line(f"{where}.host", host, 128)
    if (cwd := raw.get("cwd")) is not None:
        out["cwd"] = _line(f"{where}.cwd", cwd, 1024)
    if (timeout_s := raw.get("timeout_s")) is not None:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, int)
            or not 1 <= timeout_s <= 7200
        ):
            raise InvalidJournalEntryError(
                f"{where}.timeout_s must be an integer between 1 and 7200"
            )
        out["timeout_s"] = timeout_s
    if (env := raw.get("env")) is not None:
        if not isinstance(env, Mapping):
            raise InvalidJournalEntryError(
                f"{where}.env must be a mapping of string keys and values"
            )
        out["env"] = {
            _line(f"{where}.env key", k, 128): _text(f"{where}.env[{k}]", v)
            for k, v in env.items()
        }
    if (protected := raw.get("protected_paths")) is not None:
        out["protected_paths"] = _optional_str_list(protected, f"{where}.protected_paths")
    if (artifacts := raw.get("artifacts")) is not None:
        out["artifacts"] = _optional_str_list(artifacts, f"{where}.artifacts")
    if (policy := raw.get("display_policy")) is not None:
        if policy not in DISPLAY_POLICIES:
            raise InvalidJournalEntryError(
                f"{where}.display_policy must be one of {', '.join(DISPLAY_POLICIES)}"
            )
        out["display_policy"] = policy
    return out


def _normalize_agent_spec(raw: object, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"{where} must be an object")
    allowed = {
        "role_profile",
        "harness",
        "model",
        "effort",
        "read_only",
        "max_cost_usd",
        "worktree",
        "only_on_retry",
        "protected_paths",
        "timeout_s",
        "host",
        "cwd",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    out: dict[str, Any] = {}
    for field_name in ("role_profile", "harness", "model", "effort", "host"):
        if (val := raw.get(field_name)) is not None:
            out[field_name] = _line(f"{where}.{field_name}", val, 128)
    if (cwd := raw.get("cwd")) is not None:
        out["cwd"] = _line(f"{where}.cwd", cwd, 1024)
    if (read_only := raw.get("read_only")) is not None:
        if not isinstance(read_only, bool):
            raise InvalidJournalEntryError(f"{where}.read_only must be a boolean")
        out["read_only"] = read_only
    if (only_on_retry := raw.get("only_on_retry")) is not None:
        if not isinstance(only_on_retry, bool):
            raise InvalidJournalEntryError(f"{where}.only_on_retry must be a boolean")
        out["only_on_retry"] = only_on_retry
    if (max_cost := raw.get("max_cost_usd")) is not None:
        if isinstance(max_cost, bool) or not isinstance(max_cost, (int, float)) or max_cost <= 0:
            raise InvalidJournalEntryError(f"{where}.max_cost_usd must be a positive number")
        out["max_cost_usd"] = float(max_cost)
    if (timeout_s := raw.get("timeout_s")) is not None:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, int)
            or not 1 <= timeout_s <= 7200
        ):
            raise InvalidJournalEntryError(
                f"{where}.timeout_s must be an integer between 1 and 7200"
            )
        out["timeout_s"] = timeout_s
    if (protected := raw.get("protected_paths")) is not None:
        out["protected_paths"] = _optional_str_list(protected, f"{where}.protected_paths")
    if (worktree := raw.get("worktree")) is not None:
        if worktree not in WORKTREE_MODES:
            raise InvalidJournalEntryError(
                f"{where}.worktree must be one of {', '.join(WORKTREE_MODES)}"
            )
        out["worktree"] = worktree
    return out


def _normalize_gate_spec(raw: object, where: str) -> dict[str, Any]:
    from omnigent.entities.workflow_questions import normalize_questions

    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"{where} must be an object")
    allowed = {"questions", "timeout_s", "auto_pass_when"}
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    out: dict[str, Any] = {"questions": normalize_questions(raw.get("questions"))}
    if (timeout_s := raw.get("timeout_s")) is not None:
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, int)
            or not 60 <= timeout_s <= 604800
        ):
            raise InvalidJournalEntryError(
                f"{where}.timeout_s must be an integer between 60 and 604800"
            )
        out["timeout_s"] = timeout_s
    if (auto_pass := raw.get("auto_pass_when")) is not None:
        out["auto_pass_when"] = _line(f"{where}.auto_pass_when", auto_pass, 512)
    return out


def _normalize_subworkflow_spec(raw: object, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"{where} must be an object")
    allowed = {"workflow_id", "details"}
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    out: dict[str, Any] = {
        "workflow_id": _line(f"{where}.workflow_id", raw.get("workflow_id"), 64)
    }
    if (details := raw.get("details")) is not None:
        trimmed = _text(f"{where}.details", details).strip()
        if trimmed:
            out["details"] = trimmed
    return out


def _normalize_on_fail_spec(raw: object, where: str) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"{where} must be an object")
    allowed = {"goto", "max_attempts"}
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"{where} has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    goto = normalize_step_id(raw.get("goto"))
    max_attempts = raw.get("max_attempts", 2)
    if (
        isinstance(max_attempts, bool)
        or not isinstance(max_attempts, int)
        or not 1 <= max_attempts <= ON_FAIL_MAX_ATTEMPTS
    ):
        raise InvalidJournalEntryError(
            f"{where}.max_attempts must be an integer between 1 and {ON_FAIL_MAX_ATTEMPTS}"
        )
    return {"goto": goto, "max_attempts": max_attempts}


def _plan_step(raw: object, index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise InvalidJournalEntryError(f"steps[{index}] must be an object")
    allowed = {
        "id",
        "name",
        "goal",
        "depends_on",
        "kind",
        "check",
        "agent",
        "gate",
        "subworkflow",
        "on_fail",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"steps[{index}] has unknown fields: {', '.join(sorted(map(str, unknown)))}"
        )
    step_id = normalize_step_id(raw.get("id"))
    name = _line(f"steps[{index}].name", raw.get("name"))
    goal = raw.get("goal")
    if goal is not None and not (isinstance(goal, str) and not goal.strip()):
        # A goal can take a few lines, such as a checklist, so it keeps its line breaks.
        goal = _text(f"steps[{index}].goal", goal).strip()
    else:
        goal = None
    depends_on = raw.get("depends_on", [])
    if not isinstance(depends_on, Sequence) or isinstance(depends_on, str):
        raise InvalidJournalEntryError(f"steps[{index}].depends_on must be a list of step IDs")
    dependencies = [normalize_step_id(dependency) for dependency in depends_on]
    if len(set(dependencies)) != len(dependencies):
        raise InvalidJournalEntryError(f"step {step_id!r} lists a dependency twice")
    step: dict[str, Any] = {
        "id": step_id,
        "name": name,
        "goal": goal,
        "depends_on": dependencies,
    }
    kind = raw.get("kind")
    if kind is not None:
        if kind not in STEP_KINDS:
            raise InvalidJournalEntryError(
                f"steps[{index}].kind must be one of {', '.join(STEP_KINDS)}"
            )
        step["kind"] = kind
    elif raw.get("agent") is not None:
        step["kind"] = "agent"
    effective_kind = kind or "agent"
    if (check_raw := raw.get("check")) is not None:
        if effective_kind != "check":
            raise InvalidJournalEntryError(f"steps[{index}].check requires kind='check'")
        step["check"] = _normalize_check_spec(check_raw, f"steps[{index}].check")
    elif effective_kind == "check":
        raise InvalidJournalEntryError(f"steps[{index}] with kind='check' requires check config")
    if (agent_raw := raw.get("agent")) is not None:
        if effective_kind != "agent":
            raise InvalidJournalEntryError(f"steps[{index}].agent requires kind='agent'")
        step["agent"] = _normalize_agent_spec(agent_raw, f"steps[{index}].agent")
    if (gate_raw := raw.get("gate")) is not None:
        if effective_kind != "gate":
            raise InvalidJournalEntryError(f"steps[{index}].gate requires kind='gate'")
        step["gate"] = _normalize_gate_spec(gate_raw, f"steps[{index}].gate")
    elif effective_kind == "gate":
        raise InvalidJournalEntryError(f"steps[{index}] with kind='gate' requires gate config")
    if (sub_raw := raw.get("subworkflow")) is not None:
        if effective_kind != "subworkflow":
            raise InvalidJournalEntryError(
                f"steps[{index}].subworkflow requires kind='subworkflow'"
            )
        step["subworkflow"] = _normalize_subworkflow_spec(sub_raw, f"steps[{index}].subworkflow")
    elif effective_kind == "subworkflow":
        raise InvalidJournalEntryError(
            f"steps[{index}] with kind='subworkflow' requires subworkflow config"
        )
    if (on_fail_raw := raw.get("on_fail")) is not None:
        step["on_fail"] = _normalize_on_fail_spec(on_fail_raw, f"steps[{index}].on_fail")
    return step


def _ancestors_of(step_id: str, deps_by_id: Mapping[str, Sequence[str]]) -> set[str]:
    visited: set[str] = set()
    stack = list(deps_by_id.get(step_id, ()))
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        visited.add(current)
        stack.extend(deps_by_id.get(current, ()))
    return visited


def rewind_subgraph_steps(
    steps: Sequence[Mapping[str, Any]], *, failed_step: str, goto_step: str
) -> list[str]:
    """Steps on any forward path from *goto_step* to *failed_step* (both inclusive)."""
    deps_by_id = {str(s["id"]): list(s.get("depends_on", ())) for s in steps}
    dependents: dict[str, list[str]] = {sid: [] for sid in deps_by_id}
    for sid, deps in deps_by_id.items():
        for dep in deps:
            if dep in dependents:
                dependents[dep].append(sid)
    ancestors = _ancestors_of(failed_step, deps_by_id) | {failed_step}
    descendants: set[str] = set()
    stack = [goto_step]
    while stack:
        current = stack.pop()
        if current in descendants:
            continue
        descendants.add(current)
        stack.extend(dependents.get(current, ()))
    return sorted(ancestors & descendants)


def _check_acyclic(steps: list[dict[str, Any]]) -> None:
    """Raise if the dependencies form a cycle (Kahn's algorithm)."""
    waiting = {step["id"]: len(step["depends_on"]) for step in steps}
    dependents: dict[str, list[str]] = {step["id"]: [] for step in steps}
    for step in steps:
        for dependency in step["depends_on"]:
            dependents[dependency].append(step["id"])
    ready = [step_id for step_id, count in waiting.items() if count == 0]
    done = 0
    while ready:
        step_id = ready.pop()
        done += 1
        for dependent in dependents[step_id]:
            waiting[dependent] -= 1
            if waiting[dependent] == 0:
                ready.append(dependent)
    if done != len(steps):
        cyclic = sorted(step_id for step_id, count in waiting.items() if count > 0)
        raise InvalidJournalEntryError(
            f"the plan's dependencies form a cycle among: {', '.join(cyclic)}"
        )


def normalize_plan(
    steps: object, *, name: object, source: str = "agent", description: object = None
) -> dict[str, Any]:
    """Check a plan's name and graph and return its content, without its version.

    :param steps: The whole graph: a list of ``{"id", "name", "goal",
        "depends_on"}`` objects with unique IDs, dependencies on steps in the
        plan, and no cycles; at most :data:`PLAN_MAX_STEPS` steps and
        :data:`PLAN_MAX_RAW_BYTES` of JSON.
    :param name: The plan's goal in a few words, e.g. ``"Cut GET /orders p95
        by 20%"``: one line of at most :data:`PLAN_NAME_MAX_CHARS`.
    :param source: Who drew it, one of :data:`PLAN_SOURCES`.
    :param description: A workflow planning chat's proposed workflow description,
        checked by :func:`normalize_description`; ``None`` for none.
    :returns: ``{"name", "source", "steps"}``, plus ``description`` when given;
        the store adds ``version``.
    :raises InvalidJournalEntryError: If the name, the graph, a step or the
        description is invalid.
    """
    if name is None:
        raise InvalidJournalEntryError("a plan needs a name: its goal in a few words")
    plan_name = _line("name", name, PLAN_NAME_MAX_CHARS)
    if source not in PLAN_SOURCES:
        raise InvalidJournalEntryError(f"source must be one of {', '.join(PLAN_SOURCES)}")
    if not isinstance(steps, Sequence) or isinstance(steps, str):
        raise InvalidJournalEntryError("steps must be a list")
    if not steps:
        raise InvalidJournalEntryError("a plan needs at least one step")
    if len(steps) > PLAN_MAX_STEPS:
        raise InvalidJournalEntryError(f"a plan has at most {PLAN_MAX_STEPS} steps")
    normalized = [_plan_step(raw, index) for index, raw in enumerate(steps)]
    ids = [step["id"] for step in normalized]
    duplicates = sorted({step_id for step_id in ids if ids.count(step_id) > 1})
    if duplicates:
        raise InvalidJournalEntryError(f"step IDs must be unique: {', '.join(duplicates)}")
    known = set(ids)
    for step in normalized:
        missing = [dependency for dependency in step["depends_on"] if dependency not in known]
        if missing:
            raise InvalidJournalEntryError(
                f"step {step['id']!r} depends on steps not in the plan: {', '.join(missing)}"
            )
    _check_acyclic(normalized)
    deps_by_id = {step["id"]: step["depends_on"] for step in normalized}
    for step in normalized:
        on_fail = step.get("on_fail")
        if on_fail is not None:
            goto = on_fail["goto"]
            if goto not in known:
                raise InvalidJournalEntryError(
                    f"step {step['id']!r} on_fail.goto references unknown step {goto!r}"
                )
            if goto not in _ancestors_of(step["id"], deps_by_id):
                raise InvalidJournalEntryError(
                    f"step {step['id']!r} on_fail.goto {goto!r} must be a transitive ancestor"
                )
    content: dict[str, Any] = {"name": plan_name, "source": source, "steps": normalized}
    if description is not None:
        content["description"] = normalize_description(description)
    size = len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > PLAN_MAX_RAW_BYTES:
        raise JournalEntryTooLargeError("the plan", size, PLAN_MAX_RAW_BYTES)
    return content


def normalize_dispatch(content: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a server-written ``dispatch`` journal entry."""
    allowed = {
        "step",
        "attempt",
        "step_kind",
        "target_host",
        "session_id",
        "deferred_reason",
        "reset_steps",
    }
    unknown = set(content) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"unknown dispatch fields: {', '.join(sorted(map(str, unknown)))}"
        )
    step = normalize_step_id(content.get("step"))
    attempt = content.get("attempt", 1)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise InvalidJournalEntryError("dispatch.attempt must be a positive integer")
    step_kind = content.get("step_kind", "agent")
    if step_kind not in STEP_KINDS:
        raise InvalidJournalEntryError(
            f"dispatch.step_kind must be one of {', '.join(STEP_KINDS)}"
        )
    out: dict[str, Any] = {"step": step, "attempt": attempt, "step_kind": step_kind}
    for key in ("target_host", "session_id", "deferred_reason"):
        if (val := content.get(key)) is not None:
            out[key] = _line(f"dispatch.{key}", val, 256)
    if (reset_steps := content.get("reset_steps")) is not None:
        if not isinstance(reset_steps, Sequence) or isinstance(reset_steps, str):
            raise InvalidJournalEntryError("dispatch.reset_steps must be a list of step IDs")
        out["reset_steps"] = [normalize_step_id(sid) for sid in reset_steps]
    return out


def normalize_dispatch_result(content: Mapping[str, Any]) -> dict[str, Any]:
    """Validate a server-written ``dispatch_result`` journal entry."""
    allowed = {
        "step",
        "attempt",
        "exit_code",
        "duration_ms",
        "session_id",
        "artifacts",
        "metrics",
        "error",
    }
    unknown = set(content) - allowed
    if unknown:
        raise InvalidJournalEntryError(
            f"unknown dispatch_result fields: {', '.join(sorted(map(str, unknown)))}"
        )
    step = normalize_step_id(content.get("step"))
    attempt = content.get("attempt", 1)
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise InvalidJournalEntryError("dispatch_result.attempt must be a positive integer")
    duration_ms = content.get("duration_ms", 0)
    if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or duration_ms < 0:
        raise InvalidJournalEntryError(
            "dispatch_result.duration_ms must be a non-negative integer"
        )
    out: dict[str, Any] = {"step": step, "attempt": attempt, "duration_ms": duration_ms}
    if (session_id := content.get("session_id")) is not None:
        out["session_id"] = _line("dispatch_result.session_id", session_id, 256)
    if (exit_code := content.get("exit_code")) is not None:
        if isinstance(exit_code, bool) or not isinstance(exit_code, int):
            raise InvalidJournalEntryError("dispatch_result.exit_code must be an integer")
        out["exit_code"] = exit_code
    if (artifacts := content.get("artifacts")) is not None:
        out["artifacts"] = _optional_str_list(artifacts, "dispatch_result.artifacts")
    if (metrics := content.get("metrics")) is not None:
        if not isinstance(metrics, Mapping):
            raise InvalidJournalEntryError("dispatch_result.metrics must be an object")
        out["metrics"] = dict(metrics)
    if (error := content.get("error")) is not None:
        out["error"] = _line("dispatch_result.error", error, 1024)
    return out


def normalize_content(kind: str, content: Mapping[str, Any]) -> dict[str, Any]:
    """Check an entry's content for its kind and return the content to store.

    :param kind: One of :data:`JOURNAL_KINDS`.
    :param content: The kind's fields; for a plan, without ``version``.
    :raises InvalidJournalEntryError: If the kind is unknown, has no writer yet,
        or a field is invalid.
    """
    if kind == "status":
        unknown = set(content) - {"status", "text"}
        if unknown:
            raise InvalidJournalEntryError(f"unknown status fields: {', '.join(sorted(unknown))}")
        return normalize_status(content.get("status"), text=content.get("text"))
    if kind == "note":
        if set(content) != {"body"}:
            raise InvalidJournalEntryError("a note has exactly one field, body")
        return normalize_note(content["body"])
    if kind == "dispatch":
        return normalize_dispatch(content)
    if kind == "dispatch_result":
        return normalize_dispatch_result(content)
    if kind == "plan":
        unknown = set(content) - {"name", "source", "steps", "description"}
        if unknown:
            raise InvalidJournalEntryError(f"unknown plan fields: {', '.join(sorted(unknown))}")
        return normalize_plan(
            content.get("steps"),
            name=content.get("name"),
            source=content.get("source", "agent"),
            description=content.get("description"),
        )
    if kind in JOURNAL_KINDS:
        raise InvalidJournalEntryError(f"{kind} entries can't be written yet")
    raise InvalidJournalEntryError(f"kind must be one of {', '.join(JOURNAL_KINDS)}")
