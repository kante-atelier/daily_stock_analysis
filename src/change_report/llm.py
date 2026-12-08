# -*- coding: utf-8 -*-
"""LLM access for the change report (Anthropic SDK, JSON-schema outputs).

Models are chosen per role from settings, so the daily default (Sonnet) can be
switched to a higher model without code changes. ``LLMClient`` is a small
protocol so tests (and later other backends) can stand in.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Protocol

logger = logging.getLogger(__name__)

MAX_TOKENS = 16000
EFFORT = "medium"
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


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
