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
JOKER_BACKENDS = ("codex_cli", "hermes", "off")
DEFAULT_MODEL_FALLBACKS = "claude-fable-5-2,claude-opus-5-5,claude-sonnet-5-5"
# USD per million tokens (input/output), used only to estimate API spend for the cap.
DEFAULT_API_PRICES = "claude-fable-5-2=8/40,claude-opus-5-5=4/20,claude-sonnet-5-5=2/10"


def _env(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return value.strip() if value and value.strip() else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def notion_page_id(value: str) -> str:
    """The 32-hex page id from a pasted Notion link or id (dashes and ?query allowed); else as given."""
    raw = (value or "").strip()
    segment = raw.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]
    found = re.search(r"([0-9a-f]{8})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{12})$", segment, re.I)
    return "".join(found.groups()).lower() if found else raw


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() not in ("0", "false", "no", "off")


def read_key_file(path: str, name: str) -> str:
    """Read one ``NAME=value`` line from another tool's env file (read-only)."""
    if not path or not name:
        return ""
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, _, value = line.strip().removeprefix("export ").partition("=")
        if key.strip() == name:
            return value.strip().strip("'\"")
    return ""


def is_shared_agent_url(url: str) -> bool:
    """True for the owner's own Hermes agent on this machine (loopback, port 8642).

    That agent answers with its personal memory and its full tool set attached, and it
    stores what it is sent as memories about its owner. Machine jobs must not go there.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url or "")
        return (parts.hostname or "").lower() in ("127.0.0.1", "localhost", "::1") and parts.port == 8642
    except ValueError:
        return False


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


# Broadcast programs followed by playlist RSS: playlist id | program name | channel | upload window (KST).
# 마켓 브리핑 uploads several clips a day; only the after-close ones (15:00-18:00) are used.
DEFAULT_PROGRAMS = (
    "PLh6kUo7pqm_7boGq7-3vPXgUN2Xq6vq8i|마켓 브리핑|한국경제TV|15:00-18:00,"
    "PLQvqXcm97CTA13yvkhQFRurvvq3iRopiY|클로징벨 라이브|삼프로TV|,"
    "PLQvqXcm97CTBs7AX8GsFCNIwetbbcja1c|여의도 인사이트|삼프로TV|"
)


@dataclass
class Settings:
    watchlist: List[Tuple[str, str]] = field(default_factory=list)
    # Claude (main analysis)
    analysis_model: str = "claude-opus-5-5"
    big_event_model: str = "claude-fable-5-2"
    model_fallbacks: List[str] = field(default_factory=lambda: DEFAULT_MODEL_FALLBACKS.split(","))
    review_model: str = "claude-opus-5-5"
    debate_model: str = "claude-opus-5-5"
    judge_model: str = "claude-fable-5-2"
    llm_backend: str = "claude_cli"
    claude_bin: str = "claude"
    llm_timeout: int = 300
    anthropic_api_key: str = ""
    api_monthly_cap_usd: float = 10.0
    api_prices: str = DEFAULT_API_PRICES
    # Optional debate (off by default)
    debate_mode: str = "off"
    max_debates_per_day: int = 1
    # What counts as a change worth a new verdict
    active_move_pct: float = 3.0
    big_move_pct: float = 7.0
    active_volume_ratio: float = 2.0
    # Joker (source verification by another AI)
    joker_backend: str = "codex_cli"
    joker_model: str = ""
    joker_max_per_day: int = 2
    joker_max_per_week: int = 4
    codex_bin: str = "codex"
    codex_timeout: int = 300
    # Helper model (extraction candidates and shadow verdicts). Off unless a stateless,
    # OpenAI-compatible model endpoint is configured: no memory, no tools, JSON in and out.
    hermes_enabled: bool = False
    hermes_base_url: str = ""
    hermes_model: str = ""
    hermes_api_key: str = ""
    hermes_timeout: int = 120
    hermes_allow_shared_agent: bool = False
    data_dir: Path = Path("data/change_report")
    dart_api_key: str = ""
    eia_api_key: str = ""
    data_go_kr_key: str = ""  # 공공데이터포털 (관세청 수출입실적)
    kosis_api_key: str = ""
    ecos_api_key: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # 주식노트 (PDF note). Empty send_time = send as soon as the run is done.
    stocknote_enabled: bool = True
    stocknote_seodang: str = ""  # path of 서당's layout script; empty = Merlin's own layout
    send_time: str = ""
    notion_token: str = ""
    notion_parent_page_id: str = ""
    # News articles for the market explanation only (never for verdicts). Off unless set in the env.
    news_enabled: bool = False
    news_max_articles: int = 12
    # Broadcast (YouTube) summary for the note only (never for verdicts). Runs only with a Gemini key.
    gemini_api_key: str = ""
    broadcast_model: str = "gemini-flash-latest"
    broadcast_programs: str = ""
    broadcast_max_checks: int = 3
    broadcast_daily_minutes: int = 300
    broadcast_max_video_minutes: int = 120
    broadcast_monthly_tokens: int = 3_000_000

    @classmethod
    def from_env(cls) -> "Settings":
        mode = _env("CHANGE_REPORT_DEBATE_MODE", "off").lower()
        analysis_model = _env("CHANGE_REPORT_ANALYSIS_MODEL", "claude-opus-5-5")
        big_event_model = _env("CHANGE_REPORT_BIG_EVENT_MODEL", "claude-fable-5-2")
        backend = _env("CHANGE_REPORT_LLM_BACKEND", "claude_cli").lower()
        joker_backend = _env("JOKER_BACKEND", "codex_cli").lower()
        fallbacks = [name.strip() for name in _env("CHANGE_REPORT_MODEL_FALLBACKS", DEFAULT_MODEL_FALLBACKS).split(",")]
        api_key = _env("ANTHROPIC_API_KEY") or read_key_file(
            _env("CHANGE_REPORT_API_KEY_FILE"), _env("CHANGE_REPORT_API_KEY_NAME", "ANTHROPIC_API_KEY")
        )
        return cls(
            watchlist=parse_watchlist(_env("CHANGE_REPORT_KR_WATCHLIST", DEFAULT_KR_WATCHLIST)),
            analysis_model=analysis_model,
            big_event_model=big_event_model,
            model_fallbacks=[name for name in fallbacks if name],
            review_model=_env("CHANGE_REPORT_REVIEW_MODEL", analysis_model),
            debate_model=_env("CHANGE_REPORT_DEBATE_MODEL", analysis_model),
            judge_model=_env("CHANGE_REPORT_JUDGE_MODEL", big_event_model),
            llm_backend=backend if backend in LLM_BACKENDS else "claude_cli",
            claude_bin=_env("CHANGE_REPORT_CLAUDE_BIN", "claude"),
            llm_timeout=max(30, _env_int("CHANGE_REPORT_LLM_TIMEOUT", 300)),
            anthropic_api_key=api_key,
            api_monthly_cap_usd=_env_float("CHANGE_REPORT_API_MONTHLY_CAP_USD", 10.0),
            api_prices=_env("CHANGE_REPORT_API_PRICES", DEFAULT_API_PRICES),
            debate_mode=mode if mode in DEBATE_MODES else "off",
            max_debates_per_day=max(0, _env_int("CHANGE_REPORT_MAX_DEBATES_PER_DAY", 1)),
            active_move_pct=_env_float("CHANGE_REPORT_ACTIVE_MOVE_PCT", 3.0),
            big_move_pct=_env_float("CHANGE_REPORT_BIG_MOVE_PCT", 7.0),
            active_volume_ratio=_env_float("CHANGE_REPORT_ACTIVE_VOLUME_RATIO", 2.0),
            joker_backend=joker_backend if joker_backend in JOKER_BACKENDS else "off",
            joker_model=_env("JOKER_MODEL"),
            joker_max_per_day=max(0, _env_int("JOKER_MAX_PER_DAY", 2)),
            joker_max_per_week=max(0, _env_int("JOKER_MAX_PER_WEEK", 4)),
            codex_bin=_env("CODEX_BIN", "codex"),
            codex_timeout=max(30, _env_int("CODEX_TIMEOUT", 300)),
            hermes_enabled=_env_bool("HERMES_ENABLED", False),
            hermes_base_url=_env("HERMES_BASE_URL"),
            hermes_model=_env("HERMES_MODEL"),
            hermes_api_key=_env("HERMES_API_KEY")
            or read_key_file(_env("HERMES_API_KEY_FILE"), _env("HERMES_API_KEY_NAME")),
            hermes_timeout=max(10, _env_int("HERMES_TIMEOUT", 120)),
            hermes_allow_shared_agent=_env_bool("HERMES_ALLOW_SHARED_AGENT", False),
            data_dir=Path(_env("CHANGE_REPORT_DATA_DIR", "data/change_report")),
            dart_api_key=_env("DART_API_KEY"),
            eia_api_key=_env("EIA_API_KEY"),
            data_go_kr_key=_env("DATA_GO_KR_KEY"),
            kosis_api_key=_env("KOSIS_API_KEY"),
            ecos_api_key=_env("ECOS_API_KEY"),
            telegram_bot_token=_env("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_env("TELEGRAM_CHAT_ID"),
            stocknote_enabled=_env_bool("STOCKNOTE_ENABLED", True),
            stocknote_seodang=_env("STOCKNOTE_SEODANG"),
            send_time=_env("CHANGE_REPORT_SEND_TIME", "20:30"),
            notion_token=_env("NOTION_TOKEN"),
            notion_parent_page_id=notion_page_id(_env("NOTION_PARENT_PAGE_ID")),
            news_enabled=_env_bool("NEWS_ENABLED", True),
            news_max_articles=max(0, _env_int("NEWS_MAX_ARTICLES", 12)),
            gemini_api_key=_env("BROADCAST_GEMINI_API_KEY") or _env("GEMINI_API_KEY"),
            broadcast_model=_env("BROADCAST_GEMINI_MODEL", "gemini-flash-latest"),
            broadcast_programs=_env("BROADCAST_PROGRAMS", DEFAULT_PROGRAMS),
            broadcast_max_checks=max(0, _env_int("BROADCAST_MAX_CHECKS", 3)),
            broadcast_daily_minutes=max(10, _env_int("BROADCAST_DAILY_MINUTES", 300)),
            broadcast_max_video_minutes=max(10, _env_int("BROADCAST_MAX_VIDEO_MINUTES", 120)),
            broadcast_monthly_tokens=max(0, _env_int("BROADCAST_MONTHLY_TOKENS", 3_000_000)),
        )
