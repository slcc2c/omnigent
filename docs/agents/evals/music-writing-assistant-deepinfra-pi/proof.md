# Music Writing Assistant Setup Proof

Date: 2026-10-09

## Result

Pass for source-controlled setup preparation.

Pending for live integration and owner acceptance.

## Commands

```bash
.venv/bin/python scripts/verify_music_writing_assistant.py
.venv/bin/python -m py_compile scripts/verify_music_writing_assistant.py
git diff --check
```

## Evidence

```text
music-writing-assistant setup packet ok
```

The verifier checks:

- `agent.yaml` validates through `omnigent.spec`.
- The agent uses `harness: pi`.
- The agent pins `openai/gpt-oss-120b`.
- The agent references provider `deepinfra-music`.
- The default packet has no `os_env`, `tools`, or `terminals`.
- The provider snippet uses `api_key_ref: env:DEEPINFRA_API_KEY`, not an inline token.
- The provider snippet preserves `wire_api: chat`.
- The provider snippet preserves pricing metadata: `0.037` input and `0.17` output per million tokens.
- Direct Pi spawn env preserves `HARNESS_PI_GATEWAY_OPENAI_WIRE_API=chat`.
- Pi-native provider resolution maps the snippet to `openai-completions`.

## Blocked Check

```bash
UV_CACHE_DIR=/tmp/uv-cache-omnigent-slcp uv run --group test pytest tests/test_pi_native_credentials.py::test_openai_chat_wire_api_resolves_to_completions -q
```

Blocked by restricted network while fetching `propcache==0.5.2`.

## Pre-Mortem

Likely owner objections:

- It may sound generic rather than useful for Spencer's actual music work.
- It may invent gear/manual facts.
- It may be unclear whether cost is capped.
- It may imply privacy from provider policy while ignoring Omnigent local history.
- It may request broad vault access.

Mitigations in this packet:

- The prompt asks for concrete session-plan, idea-development, edit, and tradeoff shapes.
- The prompt tells the assistant not to claim manual/file knowledge unless provided.
- The provider pricing is recorded as metadata only, not a spending cap.
- The README calls out live checks and owner acceptance as pending.
- The default agent declares no filesystem tools.
