# -*- coding: utf-8 -*-
"""LLM access for the change report (JSON-schema outputs).

Two backends behind one small protocol:
- ``ClaudeCliLLM`` (default): calls the Claude Code CLI (``claude -p``) that is
  signed in with the owner's Claude subscription on their own computer.
- ``AnthropicLLM``: the Anthropic SDK with ANTHROPIC_API_KEY (pay per token).

Models are chosen per role from settings, so everyday analysis can use a
lighter model and the final judgment a higher one without code changes.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol

logger = logging.getLogger(__name__)

MAX_TOKENS = 16000
EFFORT = "medium"
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
CLI_TIMEOUT_SECONDS = 600
# With these set the CLI would bill an API key instead of using the subscription login.
_API_CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class LLMError(Exception):
    """The model call did not produce a usable answer."""


@dataclass
class LLMResult:
    data: Dict[str, Any]
    model: str
    usage: Dict[str, int] = field(default_factory=dict)


class LLMClient(Protocol):
    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        ...


class UsageLedger:
    """Token usage per role, stored with the verdict log for cost tracking."""

    def __init__(self) -> None:
        self.entries: List[Dict[str, Any]] = []

    def add(self, role: str, security: str, result: LLMResult) -> None:
        self.entries.append({"role": role, "security": security, "model": result.model, **result.usage})

    def for_security(self, security: str) -> List[Dict[str, Any]]:
        return [entry for entry in self.entries if entry["security"] == security]

    def totals(self) -> Dict[str, int]:
        totals: Dict[str, int] = {}
        for entry in self.entries:
            for key, value in entry.items():
                if isinstance(value, int):
                    totals[key] = totals.get(key, 0) + value
        return totals


class AnthropicLLM:
    """Claude via the official SDK. Reads ANTHROPIC_API_KEY from the environment."""

    def __init__(self) -> None:
        import anthropic

        self._anthropic = anthropic
        self._client = anthropic.Anthropic()

    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        anthropic = self._anthropic
        try:
            response = self._client.beta.messages.create(
                model=model,
                max_tokens=MAX_TOKENS,
                # The system prompt is identical for every stock: cache it.
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": user}],
                output_config={"effort": EFFORT, "format": {"type": "json_schema", "schema": schema}},
                # If a safety classifier declines, retry on Anthropic's default fallback model.
                betas=[_FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.AuthenticationError as exc:
            raise LLMError("Anthropic API key rejected") from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Anthropic rate limit") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Anthropic API error {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("Anthropic connection error") from exc

        if response.stop_reason == "refusal":
            raise LLMError("model declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError("answer cut off at max_tokens")
        text = next((block.text for block in response.content if block.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError("model returned invalid JSON") from exc
        usage = response.usage
        return LLMResult(
            data=data,
            model=response.model,
            usage={
                "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
                "cache_read_input_tokens": int(getattr(usage, "cache_read_input_tokens", 0) or 0),
                "cache_creation_input_tokens": int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
            },
        )


class ClaudeCliLLM:
    """Claude through the Claude Code CLI signed in with a Claude subscription.

    Runs ``claude -p`` with no tools, no MCP servers and no saved session: it is
    a plain question-and-answer call that must return JSON matching ``schema``.
    """

    def __init__(self, executable: str = "claude", run: Optional[Callable[..., Any]] = None):
        self._executable = executable
        self._run = run or subprocess.run

    @staticmethod
    def available(executable: str = "claude") -> bool:
        return shutil.which(executable) is not None

    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        argv = [
            self._executable,
            "-p",
            "--safe-mode",
            "--tools", "",
            "--disallowedTools", "mcp__*",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--output-format", "json",
            "--model", model,
            "--effort", EFFORT,
            "--system-prompt", system,
            "--json-schema", json.dumps(schema, ensure_ascii=False),
        ]
        env = {key: value for key, value in os.environ.items() if key not in _API_CREDENTIAL_ENV}
        try:
            completed = self._run(
                argv, input=user, capture_output=True, text=True, timeout=CLI_TIMEOUT_SECONDS, env=env
            )
        except FileNotFoundError as exc:
            raise LLMError("Claude Code CLI not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise LLMError("Claude Code CLI timed out") from exc
        try:
            envelope = json.loads((completed.stdout or "").strip())
        except json.JSONDecodeError as exc:
            raise LLMError(f"Claude Code CLI returned no JSON (exit {completed.returncode})") from exc
        if not isinstance(envelope, dict) or envelope.get("type") != "result":
            raise LLMError("unexpected Claude Code CLI output")
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            detail = str(envelope.get("result") or envelope.get("subtype") or "")[:160]
            raise LLMError(f"Claude Code CLI error: {detail}")
        data = envelope.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(str(envelope.get("result") or ""))
            except json.JSONDecodeError as exc:
                raise LLMError("Claude Code CLI answer is not JSON") from exc
        if not isinstance(data, dict):
            raise LLMError("Claude Code CLI answer is not a JSON object")
        usage = envelope.get("usage") or {}
        used_models = list((envelope.get("modelUsage") or {}).keys())
        return LLMResult(
            data=data,
            model=used_models[0] if len(used_models) == 1 else model,
            usage={
                key: int(usage.get(key) or 0)
                for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            },
        )


def build_llm(backend: str, *, claude_bin: str = "claude", api_key: str = "") -> Optional[LLMClient]:
    """Return the configured backend, or None when it cannot run here."""
    if backend == "anthropic_api":
        return AnthropicLLM() if api_key else None
    return ClaudeCliLLM(claude_bin) if ClaudeCliLLM.available(claude_bin) else None
