#!/usr/bin/env python3
from __future__ import annotations

import os
import re
from copy import deepcopy
from pathlib import Path

import yaml

from omnigent import pi_native_credentials
from omnigent.onboarding.provider_config import _parse_provider
from omnigent.runtime.workflow import configure_agent_harness_with_provider
from omnigent.spec import load, validate

ROOT = Path(__file__).resolve().parents[1]
PACKET = ROOT / "docs/agents/music-writing-assistant"
AGENT = PACKET / "agent.yaml"
PROVIDER = PACKET / "provider-snippet.yaml"
DEEPINFRA_BASE_URL = "https://api.deepinfra.com/v1/openai"
MODEL = "openai/gpt-oss-120b"


def fail(message: str) -> None:
    raise SystemExit(message)


def read(path: Path) -> str:
    if not path.is_file():
        fail(f"missing file: {path}")
    return path.read_text()


def assert_no_secret_literals() -> None:
    pattern = re.compile(
        r"(sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[0-9A-Za-z]{20,}|"
        r"deepinfra[_-]?(?:api[_-]?)?key\\s*[:=]\\s*[^\\s]+)",
        re.IGNORECASE,
    )
    for path in PACKET.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(errors="replace")
        if pattern.search(text):
            fail(f"secret-shaped literal found in {path}")


def verify_agent() -> None:
    spec = load(AGENT, expand_env=False)
    result = validate(spec)
    if result.errors:
        fail(f"agent validation failed: {result.errors!r}")

    raw = yaml.safe_load(read(AGENT))
    executor = raw.get("executor") or {}
    auth = executor.get("auth") or {}
    if executor.get("harness") != "pi":
        fail("agent must use harness: pi")
    if executor.get("model") != MODEL:
        fail(f"agent must pin model {MODEL}")
    if auth != {"type": "provider", "name": "deepinfra-music"}:
        fail("agent must use the additive deepinfra-music provider")
    for forbidden in ("os_env", "tools", "terminals"):
        if forbidden in raw:
            fail(f"agent should not include {forbidden} in the default safe packet")
    if raw.get("skills") != "none":
        fail("agent should suppress host skill discovery with skills: none")
    prompt = raw.get("prompt") or ""
    for expected in ("music-writing", "Do not claim you read files", "gear/manual claims"):
        if expected not in prompt:
            fail(f"agent prompt missing expected guard: {expected}")


def verify_provider() -> None:
    raw = yaml.safe_load(read(PROVIDER))
    providers = raw.get("providers") or {}
    body = providers.get("deepinfra-music")
    if not isinstance(body, dict):
        fail("provider-snippet.yaml must define providers.deepinfra-music")

    if body.get("default") is not False:
        fail("deepinfra-music must not become a global default")

    openai = body.get("openai") or {}
    if openai.get("api_key_ref") != "env:DEEPINFRA_API_KEY":
        fail("provider must reference DEEPINFRA_API_KEY without storing the token")
    if openai.get("base_url") != DEEPINFRA_BASE_URL:
        fail("provider must use the DeepInfra OpenAI-compatible base URL")
    if openai.get("wire_api") != "chat":
        fail("provider must use wire_api: chat")
    if (openai.get("models") or {}).get("default") != MODEL:
        fail(f"provider must default to {MODEL}")

    pricing = openai.get("pricing") or {}
    if pricing.get("input_per_million") != 0.037 or pricing.get("output_per_million") != 0.17:
        fail("provider pricing metadata drifted")

    previous = os.environ.get("DEEPINFRA_API_KEY")
    os.environ["DEEPINFRA_API_KEY"] = "test-token"
    try:
        entry = _parse_provider("deepinfra-music", body)
        family = entry.family("openai")
        direct_pi_env: dict[str, str] = {}
        configure_agent_harness_with_provider(direct_pi_env, entry, harness_type="pi")

        native_body = deepcopy(body)
        native_body["default"] = True
        native_provider = pi_native_credentials.resolve_pi_native_provider(
            config_loader=lambda: {"providers": {"deepinfra-music": native_body}}
        )
    finally:
        if previous is None:
            os.environ.pop("DEEPINFRA_API_KEY", None)
        else:
            os.environ["DEEPINFRA_API_KEY"] = previous
    if family is None:
        fail("deepinfra-music did not expose the openai family")
    if family.base_url != DEEPINFRA_BASE_URL:
        fail("parsed provider base_url mismatch")
    if family.wire_api != "chat":
        fail("parsed provider did not preserve wire_api: chat")
    if family.models.get("default") != MODEL:
        fail("parsed provider model default mismatch")
    if family.api_key != "test-token":
        fail("env api_key_ref did not resolve in the provider parser")
    if family.pricing is None:
        fail("pricing metadata did not parse")
    if family.pricing.input_per_million != 0.037 or family.pricing.output_per_million != 0.17:
        fail("parsed pricing metadata mismatch")
    if direct_pi_env.get("HARNESS_PI_GATEWAY_OPENAI_WIRE_API") != "chat":
        fail("direct Pi spawn env did not preserve wire_api: chat")
    if direct_pi_env.get("HARNESS_PI_MODEL") != MODEL:
        fail("direct Pi spawn env did not use the DeepInfra model default")
    if native_provider is None:
        fail("pi-native provider resolver returned no provider for DeepInfra")
    if native_provider.api != "openai-completions":
        fail("pi-native resolver did not map wire_api: chat to openai-completions")
    if native_provider.base_url != DEEPINFRA_BASE_URL:
        fail("pi-native resolver base_url mismatch")
    if native_provider.model != MODEL:
        fail("pi-native resolver model mismatch")


def verify_eval_artifacts() -> None:
    prompts = ROOT / "docs/agents/evals/music-writing-assistant-deepinfra-pi/prompts.md"
    text = read(prompts)
    for expected in ("Session Planning", "Voice-Preserving Edit", "Tradeoff", "Negative Cases"):
        if expected not in text:
            fail(f"eval prompts missing {expected}")


def main() -> None:
    assert_no_secret_literals()
    verify_agent()
    verify_provider()
    verify_eval_artifacts()
    print("music-writing-assistant setup packet ok")


if __name__ == "__main__":
    main()
