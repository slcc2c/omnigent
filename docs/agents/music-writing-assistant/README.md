# Music Writing Assistant — legacy Pi template

This is a reference template for the original Pi assistant. Its routing now
matches the installed registered MLflow endpoint. It is not the current buffered
candidate, a deployment instruction, or evidence of accepted writing quality.

## Files

- `agent.yaml` contains the legacy prompt and Pi configuration. It has no MCP
  tools; the installed assistant has its separately maintained read-only tools.
- `provider-snippet.yaml` references the existing local MLflow Gateway and the
  existing Keychain credential name. It contains no credential value.

## Current routing and install naming

The installed file is
`/Users/spencer/.omnigent/agents/music-writing-assistant/assistant.yaml`.
Do not overwrite it from this smaller template or replace other providers and
defaults. Keep the installed launcher and provider configuration in place.

Both agent and provider select `music-brain-writing-deepinfra-v1`, the registered
endpoint name, through `http://127.0.0.1:5002/gateway/mlflow/v1`. The registered
endpoint `e-5843e879a7ac44488928d13cf069cd31` currently maps to
`deepseek-ai/DeepSeek-V4.1-Flash`. Upstream model selection and credentials are
managed in MLflow; changing this template does not register or update an endpoint.

Full Gateway tracing is enabled for this endpoint in
`gateway/music-brain-writing-deepinfra-v1` (experiment `36`). DeepInfra retention
and local MLflow trace retention are separate: full traces retain payloads locally.
The template does not change either setting. Its Keychain reference reuses the
installed provider configuration; do not export or duplicate the stored value.

The buffered candidate and its registered prompts, immutable runtime, development
evaluation, held-out gate, and owner acceptance remain separate. This legacy Pi
template does not satisfy those gates. The current candidate is not accepted.

## Verification

Run this offline check from the repository root. It parses and validates the
template and checks the registered-route names without resolving credentials or
making a model request:

```bash
uv run --no-sync python - <<'PY'
from pathlib import Path
import yaml
from omnigent.spec import load, validate

packet = Path('docs/agents/music-writing-assistant')
agent = yaml.safe_load((packet / 'agent.yaml').read_text())
provider = yaml.safe_load((packet / 'provider-snippet.yaml').read_text())
route = provider['providers']['deepinfra-music']['openai']
assert not validate(load(packet / 'agent.yaml', expand_env=False)).errors
assert agent['executor']['model'] == route['models']['default'] == 'music-brain-writing-deepinfra-v1'
assert route['base_url'] == 'http://127.0.0.1:5002/gateway/mlflow/v1'
assert route['wire_api'] == 'chat'
assert agent['executor']['context_files'] is False
assert agent['executor']['system_prompt_mode'] == 'replace'
print('Legacy template parses; registered-route configuration matches.')
PY
```

The historical `scripts/verify_music_writing_assistant.py` pins the superseded
direct-provider setup and is not the verifier for this corrected reference.

For a visual routing check, inspect the installed assistant's model and open the
MLflow Gateway endpoint. Confirm the endpoint name, upstream model and tracing
experiment above. That read-only inspection establishes routing configuration;
successful conversations and writing acceptance require their own observed checks.
