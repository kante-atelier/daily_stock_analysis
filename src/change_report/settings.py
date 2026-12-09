# -*- coding: utf-8 -*-
"""Environment-driven settings for the change report (see .env.example)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

DEFAULT_KR_WATCHLIST = (
    "005930:삼성전자,000660:SK하이닉스,078930:GS,010950:S-Oil,012450:한화에어로스페이스"
)
DEBATE_MODES = ("off", "conditional", "all")
LLM_BACKENDS = ("claude_cli", "anthropic_api")


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def parse_watchlist(raw: str) -> List[Tuple[str, str]]:
    """Parse ``code:name,code:name``. A bare code is allowed (name = code)."""
    items: List[Tuple[str, str]] = []
    for part in re.split(r"[,\n]", raw or ""):
        part = part.strip()
        if not part:
            continue
        code, _, name = part.partition(":")
        code = code.strip().upper()
        if code:
            items.append((code, name.strip() or code))
    return items


@dataclass
class Settings:
    watchlist: List[Tuple[str, str]] = field(default_factory=list)
    analysis_model: str = "claude-sonnet-5-5"
    review_model: str = "claude-sonnet-5-5"
    debate_model: str = "claude-sonnet-5-5"
    judge_model: str = "claude-fable-5-2"
    llm_backend: str = "claude_cli"
    claude_bin: str = "claude"
    debate_mode: str = "conditional"
    max_debates_per_day: int = 1
    data_dir: Path = Path("data/change_report")
    dart_api_key: str = ""
    ecos_api_key: str = ""
    anthropic_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        mode = _env("CHANGE_REPORT_DEBATE_MODE", "conditional").lower()
        analysis_model = _env("CHANGE_REPORT_ANALYSIS_MODEL", "claude-sonnet-5-5")
        backend = _env("CHANGE_REPORT_LLM_BACKEND", "claude_cli").lower()
        return cls(
            watchlist=parse_watchlist(_env("CHANGE_REPORT_KR_WATCHLIST", DEFAULT_KR_WATCHLIST)),
            analysis_model=analysis_model,
            review_model=_env("CHANGE_REPORT_REVIEW_MODEL", analysis_model),
            debate_model=_env("CHANGE_REPORT_DEBATE_MODEL", analysis_model),
            judge_model=_env("CHANGE_REPORT_JUDGE_MODEL", "claude-fable-5-2"),
            llm_backend=backend if backend in LLM_BACKENDS else "claude_cli",
            claude_bin=_env("CHANGE_REPORT_CLAUDE_BIN", "claude"),
            debate_mode=mode if mode in DEBATE_MODES else "conditional",
            max_debates_per_day=max(0, _env_int("CHANGE_REPORT_MAX_DEBATES_PER_DAY", 1)),
            data_dir=Path(_env("CHANGE_REPORT_DATA_DIR", "data/change_report")),
            dart_api_key=_env("DART_API_KEY"),
            ecos_api_key=_env("ECOS_API_KEY"),
            anthropic_api_key=_env("ANTHROPIC_API_KEY"),
            telegram_bot_token=_env("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_env("TELEGRAM_CHAT_ID"),
        )
