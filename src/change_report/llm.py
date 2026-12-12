# -*- coding: utf-8 -*-
"""LLM access for the change report (JSON outputs) with failover.

Backends behind one small protocol:
- ``ClaudeCliLLM``: the Claude Code CLI (``claude -p``) signed in with the
  owner's Claude subscription on their own computer (default for Claude).
- ``AnthropicLLM``: the Anthropic SDK with ANTHROPIC_API_KEY. Used when the
  subscription CLI cannot answer, within a monthly spend cap (``ApiBudget``).
- ``CodexCliLLM``: the Codex CLI signed in with a ChatGPT subscription (joker).
- ``HermesLLM``: a local OpenAI-compatible endpoint (Hermes agent).

``ClaudeChain`` walks a model order (e.g. Fable -> Opus -> Sonnet) and, per
model, subscription CLI first and the API second. Every failed attempt is kept
so the report and the verdict log can say which path produced the answer.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

logger = logging.getLogger(__name__)

MAX_TOKENS = 16000
EFFORT = "medium"
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_TIMEOUT_SECONDS = 300
# With these set the CLI would bill an API key instead of using the subscription login.
_API_CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_OPENAI_CREDENTIAL_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY")

KIND_QUOTA, KIND_AUTH, KIND_TIMEOUT, KIND_UNAVAILABLE, KIND_OTHER = "quota", "auth", "timeout", "unavailable", "other"
REASON_KO = {
    KIND_QUOTA: "한도 초과",
    KIND_AUTH: "인증 만료",
    KIND_TIMEOUT: "시간 초과",
    KIND_UNAVAILABLE: "실행 불가",
    KIND_OTHER: "기타 오류",
}
BACKEND_KO = {
    "claude_cli": "구독",
    "anthropic_api": "API 크레딧",
    "codex_cli": "Codex 구독",
    "hermes": "허비서",
}
_QUOTA_WORDS = ("usage limit", "rate limit", "rate_limit", "quota", "limit reached", "credit balance", "429")
_AUTH_WORDS = (
    "not logged in", "log in", "login", "unauthorized", "authentication", "invalid api key", "oauth", "401", "403",
)


def classify_failure(text: str) -> str:
    """Map a CLI / HTTP error text to a failure kind."""
    lowered = (text or "").lower()
    if any(word in lowered for word in _QUOTA_WORDS):
        return KIND_QUOTA
    if any(word in lowered for word in _AUTH_WORDS):
        return KIND_AUTH
    return KIND_OTHER


class LLMError(Exception):
    """The model call did not produce a usable answer."""

    def __init__(self, message: str, kind: str = KIND_OTHER):
        super().__init__(message)
        self.kind = kind

    @property
    def reason_ko(self) -> str:
        return REASON_KO.get(self.kind, REASON_KO[KIND_OTHER])


@dataclass
class LLMResult:
    data: Dict[str, Any]
    model: str
    usage: Dict[str, int] = field(default_factory=dict)
    backend: str = ""
    # Failed attempts before this answer: [{"model", "backend", "kind"}]
    attempts: List[Dict[str, str]] = field(default_factory=list)
    cost_usd: float = 0.0


class LLMClient(Protocol):
    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        ...


class UsageLedger:
    """Token usage per role, stored with the verdict log for cost tracking."""

    def __init__(self) -> None:
        self.entries: List[Dict[str, Any]] = []

    def add(self, role: str, security: str, result: LLMResult) -> None:
        entry: Dict[str, Any] = {
            "role": role, "security": security, "model": result.model, "backend": result.backend, **result.usage
        }
        if result.attempts:
            entry["failed_attempts"] = result.attempts
        if result.cost_usd:
            entry["cost_usd"] = round(result.cost_usd, 4)
        self.entries.append(entry)

    def for_security(self, security: str) -> List[Dict[str, Any]]:
        return [entry for entry in self.entries if entry["security"] == security]

    def totals(self) -> Dict[str, int]:
        totals: Dict[str, int] = {}
        for entry in self.entries:
            for key, value in entry.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    totals[key] = totals.get(key, 0) + value
        return totals


# -- JSON helpers for backends without native structured output ---------------
def json_instructions(schema: Dict[str, Any]) -> str:
    return (
        "\n\n[출력 형식]\n아래 JSON 스키마에 맞는 JSON 객체 하나만 출력합니다. 설명, 머리말, 코드 블록 표시는 쓰지 않습니다.\n"
        + json.dumps(schema, ensure_ascii=False)
    )


def extract_json(text: str) -> Dict[str, Any]:
    """Pull the JSON object out of a plain-text answer."""
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise LLMError("answer is not JSON")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError as exc:
        raise LLMError("answer is not valid JSON") from exc
    if not isinstance(data, dict):
        raise LLMError("answer is not a JSON object")
    return data


def schema_problem(data: Any, schema: Dict[str, Any], path: str = "$") -> str:
    """Small JSON-schema check (type / required / enum / items). Empty string = fine."""
    kind = schema.get("type")
    if kind == "object":
        if not isinstance(data, dict):
            return f"{path}: not an object"
        for key in schema.get("required", []):
            if key not in data:
                return f"{path}.{key}: missing"
        for key, sub in (schema.get("properties") or {}).items():
            if key in data:
                problem = schema_problem(data[key], sub, f"{path}.{key}")
                if problem:
                    return problem
    elif kind == "array":
        if not isinstance(data, list):
            return f"{path}: not an array"
        for index, item in enumerate(data):
            problem = schema_problem(item, schema.get("items") or {}, f"{path}[{index}]")
            if problem:
                return problem
    elif kind == "string":
        if not isinstance(data, str):
            return f"{path}: not a string"
        if "enum" in schema and data not in schema["enum"]:
            return f"{path}: value outside enum"
    return ""


def _checked(data: Dict[str, Any], schema: Dict[str, Any]) -> Dict[str, Any]:
    problem = schema_problem(data, schema)
    if problem:
        raise LLMError(f"answer does not match the schema ({problem.split(':')[0]})")
    return data


class AnthropicLLM:
    """Claude via the official SDK. The key is passed explicitly, never via the CLI."""

    backend = "anthropic_api"

    def __init__(self, api_key: str, client: Any = None, timeout: float = DEFAULT_TIMEOUT_SECONDS):
        import anthropic

        self._anthropic = anthropic
        self._client = client or anthropic.Anthropic(api_key=api_key, timeout=timeout)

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
            raise LLMError("Anthropic API key rejected", KIND_AUTH) from exc
        except anthropic.PermissionDeniedError as exc:
            raise LLMError("Anthropic API permission denied", KIND_AUTH) from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Anthropic rate limit", KIND_QUOTA) from exc
        except anthropic.APITimeoutError as exc:
            raise LLMError("Anthropic API timed out", KIND_TIMEOUT) from exc
        except anthropic.APIStatusError as exc:
            # An empty credit balance arrives as a 400 with this wording.
            kind = KIND_QUOTA if "credit balance" in str(exc).lower() else KIND_OTHER
            raise LLMError(f"Anthropic API error {exc.status_code}", kind) from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("Anthropic connection error", KIND_UNAVAILABLE) from exc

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
            backend=self.backend,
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

    backend = "claude_cli"

    def __init__(
        self,
        executable: str = "claude",
        run: Optional[Callable[..., Any]] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self._executable = executable
        self._run = run or subprocess.run
        self._timeout = timeout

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
        # The API key stays out of the CLI: it must use the subscription login.
        env = {key: value for key, value in os.environ.items() if key not in _API_CREDENTIAL_ENV}
        try:
            completed = self._run(argv, input=user, capture_output=True, text=True, timeout=self._timeout, env=env)
        except FileNotFoundError as exc:
            raise LLMError("Claude Code CLI not found", KIND_UNAVAILABLE) from exc
        except subprocess.TimeoutExpired as exc:
            raise LLMError("Claude Code CLI timed out", KIND_TIMEOUT) from exc
        try:
            envelope = json.loads((completed.stdout or "").strip())
        except json.JSONDecodeError as exc:
            kind = classify_failure(f"{completed.stdout} {getattr(completed, 'stderr', '')}")
            raise LLMError(f"Claude Code CLI returned no JSON (exit {completed.returncode})", kind) from exc
        if not isinstance(envelope, dict) or envelope.get("type") != "result":
            raise LLMError("unexpected Claude Code CLI output")
        if envelope.get("is_error") or envelope.get("subtype") != "success":
            detail = str(envelope.get("result") or envelope.get("subtype") or "")[:160]
            raise LLMError(f"Claude Code CLI error: {detail}", classify_failure(detail))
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
            backend=self.backend,
            usage={
                key: int(usage.get(key) or 0)
                for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            },
        )


class CodexCliLLM:
    """Codex CLI signed in with a ChatGPT subscription (read-only, one-shot)."""

    backend = "codex_cli"

    def __init__(
        self,
        executable: str = "codex",
        run: Optional[Callable[..., Any]] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ):
        self._executable = executable
        self._run = run or subprocess.run
        self._timeout = timeout

    @staticmethod
    def available(executable: str = "codex") -> bool:
        return shutil.which(executable) is not None

    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        env = {key: value for key, value in os.environ.items() if key not in _OPENAI_CREDENTIAL_ENV}
        # An empty working folder: the joker sees the prompt and nothing else.
        with tempfile.TemporaryDirectory(prefix="merlin-codex-") as workdir:
            answer_path = Path(workdir) / "answer.txt"
            argv = [
                self._executable,
                "--ask-for-approval", "never",
                "exec",
                "--skip-git-repo-check",
                "--sandbox", "read-only",
                "--color", "never",
                "--ephemeral",
                "--output-last-message", str(answer_path),
            ]
            if model:
                argv += ["--model", model]
            argv.append("-")
            prompt = f"{system}\n\n{user}{json_instructions(schema)}"
            try:
                completed = self._run(
                    argv, input=prompt, capture_output=True, text=True, timeout=self._timeout, env=env, cwd=workdir
                )
            except FileNotFoundError as exc:
                raise LLMError("Codex CLI not found", KIND_UNAVAILABLE) from exc
            except subprocess.TimeoutExpired as exc:
                raise LLMError("Codex CLI timed out", KIND_TIMEOUT) from exc
            answer = answer_path.read_text(encoding="utf-8") if answer_path.exists() else ""
        if completed.returncode != 0 or not answer.strip():
            detail = f"{getattr(completed, 'stderr', '')} {completed.stdout}"
            raise LLMError(f"Codex CLI failed (exit {completed.returncode})", classify_failure(detail))
        return LLMResult(
            data=_checked(extract_json(answer), schema), model=model or "codex-default", backend=self.backend
        )


class HermesLLM:
    """Local OpenAI-compatible chat endpoint (the owner's Hermes agent)."""

    backend = "hermes"

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        http_post: Optional[Callable[..., Any]] = None,
        timeout: float = 120,
    ):
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._key = api_key
        self._post = http_post
        self._timeout = timeout

    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        import requests

        post = self._post or requests.post
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user + json_instructions(schema)},
            ],
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else {}
        try:
            response = post(self._url, json=payload, headers=headers, timeout=(5, self._timeout))
        except requests.Timeout as exc:
            raise LLMError("Hermes timed out", KIND_TIMEOUT) from exc
        except requests.RequestException as exc:
            raise LLMError("Hermes is not reachable", KIND_UNAVAILABLE) from exc
        if response.status_code != 200:
            kind = {401: KIND_AUTH, 403: KIND_AUTH, 429: KIND_QUOTA}.get(response.status_code, KIND_OTHER)
            raise LLMError(f"Hermes HTTP {response.status_code}", kind)
        try:
            body = response.json()
            text = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError("unexpected Hermes answer") from exc
        usage = body.get("usage") or {}
        return LLMResult(
            data=_checked(extract_json(str(text)), schema),
            model=str(body.get("model") or model),
            backend=self.backend,
            usage={
                "input_tokens": int(usage.get("prompt_tokens") or 0),
                "output_tokens": int(usage.get("completion_tokens") or 0),
            },
        )


# -- API spend cap ---------------------------------------------------------------
def parse_prices(raw: str) -> Dict[str, List[float]]:
    """``model=input/output`` in USD per million tokens, comma separated."""
    prices: Dict[str, List[float]] = {}
    for part in (raw or "").split(","):
        name, _, pair = part.strip().partition("=")
        try:
            dollars_in, dollars_out = (float(value) for value in pair.split("/"))
        except ValueError:
            continue
        if name.strip():
            prices[name.strip()] = [dollars_in, dollars_out]
    return prices


class ApiBudget:
    """Monthly cap for API-billed Claude calls, kept in ``api_spend.json``.

    The amounts are estimates from token counts, so the cap should sit below
    the real credit. A cap of zero or less disables API calls.
    """

    def __init__(self, path: Path, cap_usd: float, prices: Dict[str, List[float]],
                 today: Optional[Callable[[], date]] = None):
        self._path = Path(path)
        self.cap_usd = cap_usd
        self._prices = prices
        self._today = today or date.today

    def _month(self) -> str:
        return self._today().strftime("%Y-%m")

    def _load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def spent(self) -> float:
        return float(self._load().get(self._month(), {}).get("usd", 0.0))

    def allows(self) -> bool:
        return self.cap_usd > 0 and self.spent() < self.cap_usd

    def estimate(self, model: str, usage: Dict[str, int]) -> float:
        known = [pair for name, pair in self._prices.items() if model.startswith(name)]
        # An unknown model is charged at the dearest known price.
        dollars_in, dollars_out = known[0] if known else (
            max((pair[0] for pair in self._prices.values()), default=0.0),
            max((pair[1] for pair in self._prices.values()), default=0.0),
        )
        tokens_in = (
            usage.get("input_tokens", 0)
            + 1.25 * usage.get("cache_creation_input_tokens", 0)
            + 0.1 * usage.get("cache_read_input_tokens", 0)
        )
        return (tokens_in * dollars_in + usage.get("output_tokens", 0) * dollars_out) / 1_000_000

    def charge(self, model: str, usage: Dict[str, int]) -> float:
        cost = self.estimate(model, usage)
        data = self._load()
        month = data.setdefault(self._month(), {"usd": 0.0, "calls": 0})
        month["usd"] = round(float(month.get("usd", 0.0)) + cost, 6)
        month["calls"] = int(month.get("calls", 0)) + 1
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self._path)
        return cost


# -- Claude failover ---------------------------------------------------------------
class ClaudeChain:
    """Model order x (subscription CLI, then API credit).

    For a requested model the chain tries that model and then the models after
    it in ``order``. Per model: the subscription CLI first; when the CLI fails
    for quota, login or availability, the same model through the API within the
    monthly cap. ``events`` collects every failed attempt of the run.
    """

    def __init__(
        self,
        cli: Optional[LLMClient],
        api: Optional[LLMClient],
        order: List[str],
        budget: Optional[ApiBudget] = None,
    ):
        self._cli, self._api, self._order, self._budget = cli, api, list(order), budget
        self._cli_down = ""  # failure kind that makes further CLI calls pointless in this run
        self._cli_quota: set = set()  # models whose subscription quota is used up
        self.events: List[Dict[str, str]] = []
        self.api_calls = 0

    def _models(self, model: str) -> List[str]:
        if model in self._order:
            return self._order[self._order.index(model):]
        return [model] + [name for name in self._order if name != model]

    def _fail(self, attempts: List[Dict[str, str]], role: str, model: str, backend: str, kind: str) -> None:
        attempt = {"model": model, "backend": backend, "kind": kind}
        attempts.append(attempt)
        self.events.append({"role": role, **attempt})
        logger.warning("LLM attempt failed: role=%s model=%s backend=%s kind=%s", role, model, backend, kind)

    def complete_json(self, *, role: str, model: str, system: str, user: str, schema: Dict[str, Any]) -> LLMResult:
        attempts: List[Dict[str, str]] = []
        last: LLMError = LLMError("no Claude backend is available", KIND_UNAVAILABLE)
        for name in self._models(model):
            want_api = self._cli is None
            if self._cli is not None:
                if self._cli_down or name in self._cli_quota:
                    want_api = True
                else:
                    try:
                        result = self._cli.complete_json(role=role, model=name, system=system, user=user, schema=schema)
                        result.attempts = attempts
                        return result
                    except LLMError as exc:
                        last = exc
                        self._fail(attempts, role, name, "claude_cli", exc.kind)
                        if exc.kind in (KIND_AUTH, KIND_UNAVAILABLE):
                            self._cli_down = exc.kind
                        elif exc.kind == KIND_QUOTA:
                            self._cli_quota.add(name)
                        want_api = exc.kind in (KIND_QUOTA, KIND_AUTH, KIND_UNAVAILABLE)
            if not want_api or self._api is None:
                continue
            if self._budget is not None and not self._budget.allows():
                last = LLMError("monthly API cap reached", KIND_QUOTA)
                self._fail(attempts, role, name, "anthropic_api_cap", KIND_QUOTA)
                continue
            try:
                result = self._api.complete_json(role=role, model=name, system=system, user=user, schema=schema)
            except LLMError as exc:
                last = exc
                self._fail(attempts, role, name, "anthropic_api", exc.kind)
                continue
            self.api_calls += 1
            if self._budget is not None:
                result.cost_usd = self._budget.charge(name, result.usage)
            result.attempts = attempts
            return result
        raise LLMError(str(last), last.kind)


def describe_attempts(attempts: List[Dict[str, str]], model: str, backend: str) -> str:
    """Korean one-liner for the report: what failed and what answered."""
    if not attempts:
        return ""

    def label(name: str, where: str) -> str:
        if where == "anthropic_api_cap":
            return f"{name}(API 크레딧 월 상한 도달)"
        return f"{name}({BACKEND_KO.get(where, where)})"

    failed = ", ".join(
        f"{label(item['model'], item['backend'])} {REASON_KO.get(item['kind'], '오류')}"
        if item["backend"] != "anthropic_api_cap" else label(item["model"], item["backend"])
        for item in attempts
    )
    return f"{failed} → {label(model, backend)} 사용" if model else failed


def build_claude(settings: Any, budget: Optional[ApiBudget] = None) -> Optional[ClaudeChain]:
    """Claude for analysis, or None when neither the CLI nor the API can run here."""
    cli: Optional[LLMClient] = None
    if settings.llm_backend == "claude_cli" and ClaudeCliLLM.available(settings.claude_bin):
        cli = ClaudeCliLLM(settings.claude_bin, timeout=settings.llm_timeout)
    api: Optional[LLMClient] = None
    if settings.anthropic_api_key and (budget is None or budget.cap_usd > 0):
        try:
            api = AnthropicLLM(settings.anthropic_api_key, timeout=settings.llm_timeout)
        except ImportError:
            logger.warning("anthropic package is not installed; API failover is off")
    if cli is None and api is None:
        return None
    return ClaudeChain(cli, api, settings.model_fallbacks, budget)


def build_joker(settings: Any) -> Optional[LLMClient]:
    if settings.joker_backend == "codex_cli" and CodexCliLLM.available(settings.codex_bin):
        return CodexCliLLM(settings.codex_bin, timeout=settings.codex_timeout)
    if settings.joker_backend == "hermes":
        return build_hermes(settings)
    return None


def hermes_block_reason(settings: Any) -> str:
    """Korean reason the helper model is not used although it is switched on ('' when usable or off)."""
    from .settings import is_shared_agent_url

    if not settings.hermes_enabled:
        return ""
    if not settings.hermes_base_url or not settings.hermes_model:
        return "전용 통로 주소·모델 미설정"
    if is_shared_agent_url(settings.hermes_base_url) and not getattr(settings, "hermes_allow_shared_agent", False):
        return "허비서 공용 통로(8642)는 기억·도구가 붙어 쓰지 않음"
    return ""


def build_hermes(settings: Any) -> Optional[LLMClient]:
    """The helper model client, or None. There is no fallback to the owner's shared agent."""
    if not settings.hermes_enabled or hermes_block_reason(settings):
        return None
    return HermesLLM(settings.hermes_base_url, settings.hermes_api_key, timeout=settings.hermes_timeout)
