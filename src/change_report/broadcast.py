# -*- coding: utf-8 -*-
"""Today's stock broadcasts (YouTube) for the evening note. Never used for a verdict.

Runs only after the verdicts are logged and locked. Steps:

1. Follow three chosen programs by their playlist RSS (not whole channels).
2. Send each new video URL to Gemini (sound + sampled frames; the YouTube URL
   feature is a no-charge preview). If that fails or the daily minutes are
   used up, the Korean captions are sent as text instead (billed, capped per
   month). Either way Gemini returns a structured summary: outlook, claims with basis/condition/counter-view,
   mentions, promising picks, warnings, numbers to check, video times.
3. Code ties mentions to the watchlist, keeps a ledger of picks so repeated
   mentions over two weeks can be counted (with the price move since the first
   mention, computed by code).
4. Claude writes the one-page overview (common points, split views) and an
   "AI 확인 의견" for at most a few picks a day. Facts for that check are
   gathered by code (prices, DART filing list, today's news); a sentence whose
   number is not in those facts is dropped.

Everything here is reference material: any failure only adds a note.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

import requests

from .llm import LLMError
from .models import Security
from .settings import DEFAULT_PROGRAMS

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))
PLAYLIST_RSS = "https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
ATOM = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
}
HTTP_COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAI"}

MAX_VIDEOS_PER_PROGRAM = 2
REPEAT_DAYS = 14
RECHECK_DAYS = 7
TONES = ("단정", "조건부", "관심")
# Four labels the reader sees (2026-12-12, was 근거 맞음 / 일부 맞음 / 근거 확인 안 됨 / 반대 자료 있음).
CHECK_VERDICTS = ("확인", "일부 확인", "확인 못 함", "반대 자료 있음")
CLAIM_RESULTS = CHECK_VERDICTS + ("전망",)
OLD_VERDICTS = {"근거 맞음": "확인", "일부 맞음": "일부 확인", "근거 확인 안 됨": "확인 못 함"}
CHECK_LABEL = "🤖 AI 확인 의견"
NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

TRANSCRIPT_LEAD = """아래는 유튜브 주식 방송의 한국어 자막입니다. 줄 앞의 [시각]이 영상 시각입니다.
화면은 볼 수 없으므로 charts에는 자막에서 화면 자료를 직접 언급한 것만 적고, 출연자 소속은 자막에 나온 경우만 적습니다.

"""
TRANSCRIPT_LINE_SECONDS = 30
GEMINI_PROMPT = """당신은 한국 주식 방송을 정리하는 기록 담당입니다. 이 방송을 보고 아래 JSON만 출력하세요.

규칙
- 방송에서 실제로 나온 내용만 씁니다. 모르면 빈 문자열이나 빈 목록으로 둡니다.
- 사실과 출연자 의견을 구분하고, 의견은 누가 말했는지(speaker) 적습니다.
- 숫자는 방송에서 말하거나 화면에 나온 그대로 씁니다.
- time은 그 말이 나온 영상 시각(예: "12:34" 또는 "1:02:03")입니다.
- picks: 출연자가 "유망하다, 오를 것 같다, 담아라, 관심 가져라"고 한 종목이나 업종. 보유 여부와 관계없이 모두.
  tone은 단정(확신하며 말함), 조건부(조건을 달고 말함), 관심(지켜보라는 정도) 중 하나.
  has_numbers는 근거로 구체적 숫자(실적, 수주, 목표가 등)를 댔으면 true.
- warnings: "조심하라, 과열이다, 지금 사면 늦다"처럼 경계한 종목·업종.
- numbers_to_check: 근거로 든 숫자 가운데 공시·통계로 확인할 만한 것.

{
  "speakers": [{"name": "", "affiliation": "소속(회사·직함)"}],
  "outlook": ["시장 전망 핵심 3~5줄"],
  "sectors": ["다룬 업종·종목 이름"],
  "claims": [{"speaker": "", "claim": "주장", "basis": "근거", "condition": "언제 생각이 바뀌는지/조건", "counter": "반대 의견이 있었으면", "time": ""}],
  "charts": [{"what": "화면에 나온 차트·자료의 요지", "time": ""}],
  "mentions": [{"name": "", "code": "6자리 종목코드, 모르면 빈 문자열", "speaker": "", "stance": "긍정|부정|중립", "summary": "한 말 요약", "basis": "근거", "time": ""}],
  "picks": [{"name": "", "code": "", "kind": "stock|sector", "speaker": "", "claim": "", "basis": "", "condition": "", "horizon": "기간(말했으면)", "tone": "단정|조건부|관심", "has_numbers": false, "time": ""}],
  "warnings": [{"name": "", "code": "", "kind": "stock|sector", "speaker": "", "claim": "", "time": ""}],
  "numbers_to_check": [{"text": "", "speaker": "", "time": ""}]
}"""

OVERVIEW_SYSTEM = """당신은 멀린의 방송 정리 담당입니다. 오늘 주식 방송 프로그램들의 정리본(JSON)만 보고, 1분 안에 읽히는 비교 요약을 씁니다.

- common: 여러 프로그램이 같이 말한 것(최대 3개). 어느 프로그램인지 괄호로 적습니다.
- split: 프로그램이나 출연자끼리 의견이 갈린 것(최대 3개). "주제: A는 ~, B는 ~" 형식.
- 정리본에 없는 내용, 기억이나 다른 자료는 보태지 않습니다. 숫자는 정리본에 나온 그대로만 씁니다.
- 출연자 의견을 사실처럼 쓰지 않습니다."""

OVERVIEW_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "common": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "split": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
    },
    "required": ["common", "split"],
    "additionalProperties": False,
}

CHECK_SYSTEM = """당신은 멀린의 투자 의견 담당입니다. 방송 출연자가 유망하다고 한 종목을, 이해관계 없는 노련한 투자자로서 봅니다.
읽는 사람이 알고 싶은 것은 하나입니다: "이 종목이 앞으로 오를까? 지금 사면 돈을 벌 수 있을까?"
지난 자료는 그 예측을 위한 도구일 뿐입니다. 과거를 정리하지 말고 앞을 내다보십시오. 틀릴 수 있어도 판단을 피하지 않습니다.

[AI 의견 opinion] 핵심입니다. 2~3문장, 150자 안팎으로 짧게 씁니다. 수첩에서 가장 크게 보입니다.
- 첫 문장: 앞으로 1~3개월 이 종목(업종)이 오를 쪽인지 내릴 쪽인지 당신의 예측과 그 이유 하나.
- 결론은 하나로 냅니다. "A일 수도 B일 수도 있어 종합적으로 판단해야 한다", "애매하다" 같은 결론은 쓰지 않습니다.
- 양쪽 근거가 비슷해도 조금이라도 더 우세한 쪽을 고르고, 왜 그쪽이 우세한지 한 줄로 밝힙니다. 예: "반등 재료도 작지 않지만, 하락 쪽 근거가 조금 더 많아 내릴 쪽으로 봅니다."
- 예측이 틀릴 때를 대비한 변명성 단서를 늘어놓지 않습니다.
- 둘째 문장: 지금 들어가면 무엇이 가장 위험한지(예: 이미 많이 올라 기대가 가격에 들어감, 한 번의 이벤트에 기댐), 또는 무엇이 기회인지.
- 필요하면 셋째 문장: 예측이 맞는지 가장 먼저 드러날 신호 하나.
- 숫자는 꼭 필요한 것 한두 개만, 자료(F번호)에 있는 것만 씁니다. F번호는 쓰지 않습니다.
- 업종과 사업에 대한 일반적인 지식으로 추론해도 됩니다. 자료로 확인되지 않은 것을 나열하지 않습니다.
- 지금 사서 수익이 날지, 사려면 언제가 좋은지 분명히 말합니다. "참고용", "투자 권유 아님" 같은 면책 문구는 쓰지 않습니다.

[주장별 확인 claims] 그다음 뒷받침 자료를 정리합니다. 수첩에는 확인된 것만 짧게 보입니다.

- 주어진 자료(F번호)만 씁니다. 기억이나 다른 자료는 쓰지 않습니다.
- 출연자의 말을 확인할 수 있는 작은 주장 2~4개로 나눕니다. 한 주장이 맞았다고 다른 주장까지 맞다고 하지 않습니다.
  예: "조선주가 시장보다 잘 버텼다"(지난 사실) / "수주가 늘고 있다"(지난 사실) / "실적이 좋아질 것"(앞으로의 전망)
- kind는 사실(이미 일어난 일) 또는 전망(앞으로의 일)입니다.
- 사실의 result는 확인, 일부 확인, 확인 못 함, 반대 자료 있음 중 하나입니다.
  자료로 확인할 수 없으면 "확인 못 함"입니다. 추측으로 채우지 않습니다.
  가격 자료로 주가 흐름은 확인할 수 있어도, 업종 전체나 수주·실적까지 확인한 것은 아닙니다.
- 전망의 result는 "전망"입니다. 지금 맞고 틀림을 정하지 않습니다.
- line은 그 판단의 이유를 40자 안팎의 짧은 한 문장으로 쓰고(숫자는 하나까지), 끝에 근거 자료 번호를 [F1]처럼 붙입니다. 확인 또는 일부 확인이면 자료로 확인된 부분만 씁니다(확인하지 못한 부분은 AI 의견에서 다룹니다). 확인 못 함이면 무엇이 없어서 확인하지 못했는지 씁니다.
- 숫자는 자료에 있는 그대로만 씁니다. 계산하거나 반올림하지 않습니다.
- watch는 다음에 무엇을 보면 이 말이 맞았는지 알 수 있는지 한 줄입니다."""

CHECK_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "kind": {"type": "string", "enum": ["사실", "전망"]},
                    "result": {"type": "string", "enum": list(CLAIM_RESULTS)},
                    "line": {"type": "string"},
                },
                "required": ["claim", "kind", "result", "line"],
                "additionalProperties": False,
            },
        },
        "opinion": {"type": "string"},
        "watch": {"type": "string"},
    },
    "required": ["opinion", "claims", "watch"],
    "additionalProperties": False,
}


def parse_check(data: Dict[str, Any], numbered: List[str], pick: Dict[str, Any]) -> Dict[str, Any]:
    """Claim rows the AI wrote, kept only when every number is in the numbered facts (or the broadcast's words)."""
    source = "\n".join(numbered)
    said = "\n".join([source, pick.get("claim", ""), pick.get("basis", "")])
    claims = []
    for row in data.get("claims", []) or []:
        if not isinstance(row, dict):
            continue
        claim, line = _str(row.get("claim")), _str(row.get("line"))
        kind = "전망" if _str(row.get("kind")) == "전망" else "사실"
        outcome = "전망" if kind == "전망" else _str(row.get("result"))
        if not claim or outcome not in CLAIM_RESULTS or unsupported_numbers(claim, said):
            continue
        if unsupported_numbers(line, source):
            line = ""  # a number that is not in the facts never reaches the page
        claims.append({"claim": claim, "kind": kind, "result": outcome, "line": line})
    watch = _str(data.get("watch"))
    # The auditor's opinion may interpret, but a sentence with a number that is not in the facts is dropped.
    opinion = " ".join(part for part in re.split(r"(?<=[.!?])\s+", _str(data.get("opinion")))
                       if part and not unsupported_numbers(part, said))
    return {"verdict": overall_verdict(claims), "opinion": opinion, "claims": claims,
            "lines": [item["line"] for item in claims if item["line"]],
            "watch": "" if unsupported_numbers(watch, source) else watch, "facts": numbered}


def overall_verdict(claims: List[Dict[str, str]]) -> str:
    """The card's label, decided by code from the fact claims (forecasts never count)."""
    facts = [claim["result"] for claim in claims if claim.get("kind") == "사실"]
    if "반대 자료 있음" in facts:
        return "반대 자료 있음"
    if facts and all(result == "확인" for result in facts):
        return "확인"
    if any(result in ("확인", "일부 확인") for result in facts):
        return "일부 확인"
    return "확인 못 함"


# -- settings and small helpers ---------------------------------------------------------------
@dataclass
class Program:
    playlist_id: str
    name: str
    channel: str = ""
    window: Optional[Tuple[str, str]] = None  # ("15:00", "18:00") KST


def parse_programs(raw: str) -> List[Program]:
    programs = []
    for part in re.split(r"[,\n]", raw or ""):
        bits = [bit.strip() for bit in part.split("|")]
        if not bits or not bits[0]:
            continue
        window = None
        if len(bits) > 3 and re.match(r"^\d{2}:\d{2}-\d{2}:\d{2}$", bits[3]):
            start, end = bits[3].split("-")
            window = (start, end)
        programs.append(Program(bits[0], bits[1] if len(bits) > 1 and bits[1] else bits[0],
                                bits[2] if len(bits) > 2 else "", window))
    return programs


def norm_name(name: str) -> str:
    return re.sub(r"[\s·()（）]", "", str(name or "")).lower()


def norm_code(code: str) -> str:
    match = re.search(r"\d{6}", str(code or ""))
    return match.group(0) if match else ""


def seconds_of(stamp: str) -> Optional[int]:
    parts = str(stamp or "").strip().split(":")
    if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
        return None
    total = 0
    for part in parts:
        total = total * 60 + int(part)
    return total


# Words whose opposite flips the meaning. 2026-12-11: captions said "내년 금리 인상 한 번" and the summary
# said "인하는 1회". A summary line that uses one side while the captions around it use only the other
# side is dropped, never rewritten.
# Only pairs that measured clean on 4 caption files (2026-12-10~11): 상승/하락, 증가/감소 and the like turn
# up on both sides of almost any minute of talk. A word only counts at the start of a word ("확인하다" is
# not "인하"), except after "금리" ("금리인하").
OPPOSITES = (("인상", "인하"), ("순매수", "순매도"), ("흑자", "적자"))
WINDOW_BEFORE, WINDOW_AFTER = 60, 120  # seconds of captions around the stated time


def caption_window(snippets: List[Tuple[float, str]], stamp: str) -> str:
    """Captions around ``stamp``; all captions when the time is missing or unreadable."""
    at = seconds_of(stamp)
    if at is None:
        return " ".join(text for _, text in snippets)
    return " ".join(text for start, text in snippets if at - WINDOW_BEFORE <= start <= at + WINDOW_AFTER)


def flipped_words(summary: str, captions: str) -> List[str]:
    """``said↔heard`` pairs where the summary uses a word and the captions mostly use its opposite.

    "Mostly" is at least twice as often: auto captions mishear a word now and then (12-11 had one
    "인하" among the "인상"s), so a single stray opposite or a single stray match does not decide it.
    """
    found = []
    for pair in OPPOSITES:
        for word, other in (pair, pair[::-1]):
            said = _count_word(summary, word)
            if said and _count_word(captions, other) >= max(1, 2 * _count_word(captions, word)):
                found.append(f"{word}↔{other}")
    return found


def _count_word(text: str, word: str) -> int:
    return len(re.findall(rf"(?:(?<![가-힣])|(?<=금리)){word}", text or ""))


DIRECTION_FIELDS = {
    "claims": ("claim", "basis", "counter", "condition"),
    "picks": ("claim", "basis", "condition"),
    "warnings": ("claim",),
    "mentions": ("summary", "basis"),
    "numbers_to_check": ("text",),
}


def drop_flipped(analysis: Dict[str, Any], snippets: List[Tuple[float, str]]) -> Tuple[Dict[str, Any], List[str]]:
    """Copy of ``analysis`` without what disagrees with the captions in direction.

    A flipped main field (the claim itself) drops the row; a flipped side field (basis, counter, ...)
    is emptied and the row stays, so a pick is still recorded for scoring.
    """
    if not snippets:
        return analysis, []
    cleaned, dropped = dict(analysis), []
    for key, fields in DIRECTION_FIELDS.items():
        kept = []
        for row in analysis.get(key) or []:
            window = caption_window(snippets, row.get("time", ""))
            row, main_flipped = dict(row), False
            for position, name in enumerate(fields):
                flips = flipped_words(str(row.get(name, "")), window)
                if not flips:
                    continue
                dropped.append(f"{row.get('time') or '시각 없음'} {name} {', '.join(flips)}")
                if position == 0:
                    main_flipped = True
                    break
                row[name] = ""
            if not main_flipped:
                kept.append(row)
        cleaned[key] = kept
    everything = " ".join(text for _, text in snippets)
    outlook = []
    for line in analysis.get("outlook") or []:
        flips = flipped_words(line, everything)
        if flips:
            dropped.append(f"전망 {', '.join(flips)}")
        else:
            outlook.append(line)
    cleaned["outlook"] = outlook
    return cleaned, dropped


def time_link(video_id: str, stamp: str) -> str:
    seconds = seconds_of(stamp)
    url = WATCH_URL.format(video_id=video_id)
    return f"{url}&t={seconds}s" if seconds is not None else url


def numbers_in(text: str) -> List[str]:
    return [match.replace(",", "") for match in NUMBER_RE.findall(text or "")]


def unsupported_numbers(sentence: str, source: str) -> List[str]:
    known = set(numbers_in(source))
    # Fact ids like F1 are references, not figures.
    return [number for number in numbers_in(re.sub(r"\[F\d+\]", "", sentence)) if number not in known]


def _str(value: Any) -> str:
    return str(value or "").strip()


def _items(value: Any, keys: Tuple[str, ...]) -> List[Dict[str, Any]]:
    """Keep only dict rows with string fields (Gemini output is not trusted to follow the schema)."""
    rows = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict):
            row = {key: _str(item.get(key)) for key in keys}
            if any(row.values()):
                rows.append(row)
    return rows


def clean_analysis(data: Dict[str, Any]) -> Dict[str, Any]:
    picks = []
    for item in data.get("picks") if isinstance(data.get("picks"), list) else []:
        if not isinstance(item, dict) or not _str(item.get("name")):
            continue
        tone = _str(item.get("tone"))
        picks.append({
            "name": _str(item.get("name")), "code": norm_code(item.get("code")),
            "kind": "sector" if _str(item.get("kind")) == "sector" else "stock",
            "speaker": _str(item.get("speaker")), "claim": _str(item.get("claim")),
            "basis": _str(item.get("basis")), "condition": _str(item.get("condition")),
            "horizon": _str(item.get("horizon")), "tone": tone if tone in TONES else "관심",
            "has_numbers": bool(item.get("has_numbers")) and bool(NUMBER_RE.search(_str(item.get("basis")))),
            "time": _str(item.get("time")),
        })
    warnings = _items(data.get("warnings"), ("name", "code", "kind", "speaker", "claim", "time"))
    for row in warnings:
        row["code"] = norm_code(row["code"])
    mentions = _items(data.get("mentions"), ("name", "code", "speaker", "stance", "summary", "basis", "time"))
    for row in mentions:
        row["code"] = norm_code(row["code"])
    return {
        "speakers": _items(data.get("speakers"), ("name", "affiliation")),
        "outlook": [_str(line) for line in data.get("outlook") or [] if _str(line)][:5],
        "sectors": [_str(line) for line in data.get("sectors") or [] if _str(line)][:12],
        "claims": _items(data.get("claims"), ("speaker", "claim", "basis", "condition", "counter", "time"))[:8],
        "charts": _items(data.get("charts"), ("what", "time"))[:5],
        "mentions": mentions,
        "picks": picks,
        "warnings": warnings,
        "numbers_to_check": _items(data.get("numbers_to_check"), ("text", "speaker", "time"))[:8],
    }


def parse_gemini(payload: Dict[str, Any]) -> Dict[str, Any]:
    candidates = payload.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"no candidates: {payload.get('promptFeedback') or {}}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict)).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise RuntimeError("answer is not JSON")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise RuntimeError("answer is not a JSON object")
    return clean_analysis(data)


def format_transcript(snippets: List[Tuple[float, str]], limit_seconds: Optional[int] = None) -> str:
    """Caption snippets -> "[m:ss] text" lines, one per ~30 seconds, cut at the clip limit."""
    lines: List[str] = []
    start, words = None, []
    for at, text in snippets:
        if limit_seconds and at > limit_seconds:
            break
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        if not text or text.startswith("["):  # [음악], [박수]
            continue
        if start is None:
            start = at
        words.append(text)
        if at - start >= TRANSCRIPT_LINE_SECONDS:
            lines.append(f"[{_stamp(start)}] {' '.join(words)}")
            start, words = None, []
    if words and start is not None:
        lines.append(f"[{_stamp(start)}] {' '.join(words)}")
    return "\n".join(lines)


def _stamp(seconds: float) -> str:
    total = int(seconds)
    hours, rest = divmod(total, 3600)
    return f"{hours}:{rest // 60:02d}:{rest % 60:02d}" if hours else f"{rest // 60}:{rest % 60:02d}"


def default_transcript(video_id: str) -> Optional[List[Tuple[float, str]]]:
    """Korean captions (uploaded or automatic) or None. Needs youtube-transcript-api."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        logger.info("youtube-transcript-api is not installed; videos are sent to Gemini as video")
        return None
    try:
        fetched = YouTubeTranscriptApi().fetch(video_id, languages=["ko"])
    except Exception as exc:  # no captions, blocked, layout change
        logger.info("No captions for %s: %s", video_id, type(exc).__name__)
        return None
    return [(float(item.start), str(item.text)) for item in fetched]


def watch_page_skip(html: str) -> Tuple[Optional[str], Optional[int]]:
    """(skip reason or None, length in seconds or None) from the public watch page."""
    length = re.search(r'"lengthSeconds":"(\d+)"', html)
    seconds = int(length.group(1)) if length else None
    status = re.search(r'"playabilityStatus":\{"status":"([A-Z_]+)"', html)
    if status and status.group(1) != "OK":
        return f"재생 불가({status.group(1).lower()})", seconds
    if '"isLiveNow":true' in html or '"isUpcoming":true' in html:
        return "생방송 중이거나 예정", seconds
    if '"isMembersOnly":true' in html:
        return "회원 전용", seconds
    return None, seconds


def affiliation_of(speaker: str, speakers: List[Dict[str, str]]) -> str:
    for row in speakers:
        if row["name"] and row["name"] in speaker or (speaker and speaker in row["name"]):
            return row["affiliation"]
    return ""


# -- the desk ---------------------------------------------------------------------------------
HttpGet = Callable[..., Any]
HttpPost = Callable[..., Any]
PriceReader = Callable[[str, str, str], Any]
CodeResolver = Callable[[str], str]
TranscriptFetcher = Callable[[str], Optional[List[Tuple[float, str]]]]
FilingLister = Callable[[str, date], List[Dict[str, str]]]


@dataclass
class BroadcastDesk:
    data_dir: Path
    gemini_api_key: str
    gemini_model: str = "gemini-flash-latest"
    programs: List[Program] = field(default_factory=lambda: parse_programs(DEFAULT_PROGRAMS))
    llm: Any = None  # Claude (overview and AI checks)
    claude_model: str = ""
    ledger: Any = None
    max_checks: int = 3
    daily_minutes: int = 300
    max_video_minutes: int = 120
    monthly_tokens: int = 3_000_000  # billed caption tokens only; the key is shared with other tools
    video_fps: float = 0.2
    timeout: int = 900
    http_get: Optional[HttpGet] = None
    http_post: Optional[HttpPost] = None
    price_reader: Optional[PriceReader] = None
    resolve_code: Optional[CodeResolver] = None
    list_filings: Optional[FilingLister] = None
    transcript: Optional[TranscriptFetcher] = None
    dry_run: bool = False  # a preview reads and caches videos but never writes the picks ledger or check log
    notes: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir) / "broadcast"
        self._get = self.http_get or requests.get
        self._post = self.http_post or requests.post

    # files
    def _video_path(self, video_id: str) -> Path:
        return self.data_dir / "videos" / f"{video_id}.json"

    def _load(self, name: str, default: Any) -> Any:
        path = self.data_dir / name
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _save(self, name: str, data: Any) -> None:
        path = self.data_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)

    # 1. find today's videos
    def _fetch(self, url: str, timeout: int = 20) -> str:
        response = self._get(url, headers=HTTP_HEADERS, cookies=HTTP_COOKIES, timeout=timeout)
        response.raise_for_status()
        return response.text

    def videos_for(self, program: Program, trade_date: date, until: datetime) -> List[Dict[str, Any]]:
        xml_text = self._fetch(PLAYLIST_RSS.format(playlist_id=program.playlist_id))
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
        found = []
        for node in root.findall("atom:entry", ATOM):
            video_id = _str(node.findtext("yt:videoId", default="", namespaces=ATOM))
            raw = _str(node.findtext("atom:published", default="", namespaces=ATOM))
            if not video_id or not raw:
                continue
            try:
                published = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(KST)
            except ValueError:
                continue
            if published.date() != trade_date or published > until:
                continue
            hhmm = published.strftime("%H:%M")
            if program.window and not (program.window[0] <= hhmm <= program.window[1]):
                continue
            link = node.find("atom:link", ATOM)
            url = (link.get("href") if link is not None else "") or WATCH_URL.format(video_id=video_id)
            if "/shorts/" in url:
                continue
            found.append({"video_id": video_id, "title": _str(node.findtext("atom:title", default="", namespaces=ATOM)),
                          "published": published.isoformat(timespec="minutes"), "url": WATCH_URL.format(video_id=video_id)})
        found.sort(key=lambda item: item["published"], reverse=True)
        return found[:MAX_VIDEOS_PER_PROGRAM]

    # 2. Gemini
    def _gemini(self, video_id: str, clip_seconds: Optional[int], transcript: str = "") -> Tuple[Dict[str, Any], int]:
        if transcript:
            parts: List[Dict[str, Any]] = [{"text": TRANSCRIPT_LEAD + transcript}, {"text": GEMINI_PROMPT}]
        else:
            metadata: Dict[str, Any] = {"fps": self.video_fps}
            if clip_seconds:
                metadata.update(start_offset="0s", end_offset=f"{int(clip_seconds)}s")
            parts = [{"file_data": {"file_uri": WATCH_URL.format(video_id=video_id)}, "video_metadata": metadata},
                     {"text": GEMINI_PROMPT}]
        config: Dict[str, Any] = {"temperature": 0.2, "responseMimeType": "application/json"}
        if not transcript:
            config["mediaResolution"] = "MEDIA_RESOLUTION_LOW"
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}
        response = self._post(GEMINI_URL.format(model=self.gemini_model), json=body, timeout=self.timeout,
                              headers={"x-goog-api-key": self.gemini_api_key, "Content-Type": "application/json"})
        if response.status_code >= 400:
            raise RuntimeError(f"Gemini HTTP {response.status_code}")
        payload = response.json()
        tokens = int((payload.get("usageMetadata") or {}).get("totalTokenCount") or 0)
        return parse_gemini(payload), tokens

    def _month_usage(self, today: date) -> Dict[str, int]:
        usage = self._load("usage.json", {})
        return usage if isinstance(usage, dict) else {}

    def _charge(self, today: date, tokens: int) -> None:
        usage = self._month_usage(today)
        month = today.strftime("%Y-%m")
        usage[month] = int(usage.get(month, 0)) + tokens
        self._save("usage.json", {key: value for key, value in usage.items() if key >= (today - timedelta(days=400)).strftime("%Y-%m")})

    def analyse(self, program: Program, video: Dict[str, Any], budget: Dict[str, int],
                today: Optional[date] = None) -> Optional[Dict[str, Any]]:
        today = today or datetime.now(KST).date()
        cached = self._load(f"videos/{video['video_id']}.json", None)
        if cached and cached.get("status") == "ok":
            return cached
        try:
            skip, length = watch_page_skip(self._fetch(video["url"]))
        except Exception as exc:  # the watch page is only a pre-check
            logger.info("Watch page unavailable for %s: %s", video["video_id"], type(exc).__name__)
            skip, length = None, None
        if skip:
            self.notes.append(f"방송 건너뜀: {program.name} 「{video['title']}」 ({skip})")
            return None
        clip_limit = self.max_video_minutes * 60
        clip = clip_limit if (length is None or length > clip_limit) else None
        analysis, tokens, text = None, 0, ""
        cost = min(length or clip_limit, clip_limit)
        if budget["used"] + cost <= self.daily_minutes * 60:
            # YouTube URL input is a no-charge preview feature (official docs, checked 2026-12-10): try it first.
            budget["used"] += cost
            try:
                analysis, tokens = self._gemini(video["video_id"], clip)
            except Exception as exc:
                logger.warning("Gemini video analysis failed for %s: %s", video["video_id"], exc)
        else:
            self.notes.append(f"방송 영상 분석 한도(하루 {self.daily_minutes}분)라 자막으로 정리 시도: {program.name}")
        if analysis is None:
            # Captions are ordinary billed text tokens: only this path counts toward the monthly cap.
            if int(self._month_usage(today).get(today.strftime("%Y-%m"), 0)) >= self.monthly_tokens:
                self.notes.append(f"이번 달 자막 분석 한도({self.monthly_tokens:,}토큰)에 닿아 건너뜀: {program.name}")
                return None
            snippets = (self.transcript or default_transcript)(video["video_id"])
            text = format_transcript(snippets, clip_limit) if snippets else ""
            if not text:
                self.notes.append(f"방송 분석 실패: {program.name} 「{video['title']}」")
                return None
            try:
                analysis, tokens = self._gemini(video["video_id"], clip, text)
            except Exception as exc:
                logger.warning("Gemini caption analysis failed for %s: %s", video["video_id"], exc)
                self.notes.append(f"방송 분석 실패: {program.name} 「{video['title']}」")
                return None
            self._charge(today, tokens)
        record = {**video, "status": "ok", "program": program.name, "channel": program.channel,
                  "source": "자막" if text else "영상", "tokens": tokens,
                  "clipped_minutes": self.max_video_minutes if clip else 0, "analysis": analysis}
        self._save(f"videos/{video['video_id']}.json", record)
        return record

    def check_directions(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Drop summary rows that say the opposite of the captions (code only, no AI call)."""
        try:
            snippets = (self.transcript or default_transcript)(record["video_id"]) or []
        except Exception as exc:  # captions are only a check here
            logger.info("Captions for the direction check failed: %s", type(exc).__name__)
            snippets = []
        if not snippets:
            self.notes.append(f"자막을 받지 못해 방송 요약의 방향을 자막과 맞춰 보지 못함: {record['program']}")
            return {**record, "direction_check": "자막 없음"}
        analysis, dropped = drop_flipped(record["analysis"], snippets)
        if dropped:
            self.notes.append(f"방송 요약이 자막과 반대 방향이라 뺌: {record['program']} ({'; '.join(dropped)})")
        return {**record, "analysis": analysis, "direction_check": "확인", "direction_dropped": dropped}

    # 3. code-only parts
    def holdings(self, records: List[Dict[str, Any]], securities: List[Security]) -> Dict[str, List[Dict[str, str]]]:
        found: Dict[str, List[Dict[str, str]]] = {security.key: [] for security in securities}
        for record in records:
            speakers = record["analysis"]["speakers"]
            for mention in record["analysis"]["mentions"]:
                for security in securities:
                    if (mention["code"] and mention["code"] == security.code) or norm_name(mention["name"]) == norm_name(security.name):
                        found[security.key].append({
                            **mention, "program": record["program"], "affiliation": affiliation_of(mention["speaker"], speakers),
                            "link": time_link(record["video_id"], mention["time"]),
                        })
        return found

    def _code(self, name: str, code: str) -> str:
        if code:
            return code
        if self.resolve_code is None:
            return ""
        try:
            return norm_code(self.resolve_code(name))
        except Exception as exc:
            logger.info("Stock code lookup failed: %s", type(exc).__name__)
            return ""

    def _closes(self, code: str, trade_date: date, days: int = 400) -> List[Tuple[str, float]]:
        if not code or self.price_reader is None:
            return []
        try:
            frame = self.price_reader(code, (trade_date - timedelta(days=days)).isoformat(), trade_date.isoformat())
        except Exception as exc:
            logger.info("Price lookup failed for a broadcast pick: %s", type(exc).__name__)
            return []
        if frame is None or not len(frame) or "Close" not in getattr(frame, "columns", []):
            return []
        frame = frame[frame["Close"].notna()].sort_index()
        return [(index.date().isoformat(), float(value)) for index, value in frame["Close"].items()]

    def update_ledger(self, records: List[Dict[str, Any]], trade_date: date) -> List[Dict[str, Any]]:
        """Today's picks replace any earlier rows of the same day. Older rows are never dropped:
        a pick is a forecast, and it can only be scored later if it is still on file."""
        day = trade_date.isoformat()
        path = self.data_dir / "picks.json"
        stored = self._load("picks.json", None)
        if not isinstance(stored, list):
            if path.exists() and not self.dry_run:  # unreadable ledger: set it aside instead of writing over it
                path.replace(path.with_name(f"picks.unreadable-{day}.json"))
                self.notes.append("유망주 원장을 읽지 못해 따로 보관하고 새로 시작함")
            stored = []
        rows = [row for row in stored if row.get("date") != day]
        for record in records:
            speakers = record["analysis"]["speakers"]
            for pick in record["analysis"]["picks"]:
                code = self._code(pick["name"], pick["code"]) if pick["kind"] == "stock" else ""
                rows.append({"date": day, "program": record["program"], "video_id": record["video_id"],
                             "name": pick["name"], "code": code, "kind": pick["kind"], "speaker": pick["speaker"],
                             "affiliation": affiliation_of(pick["speaker"], speakers), "tone": pick["tone"],
                             "claim": pick["claim"], "has_numbers": pick["has_numbers"]})
        if not self.dry_run:
            self._save("picks.json", rows)
        return rows

    def repeated(self, rows: List[Dict[str, Any]], trade_date: date) -> List[Dict[str, Any]]:
        since = (trade_date - timedelta(days=REPEAT_DAYS - 1)).isoformat()
        groups: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if row["date"] < since:
                continue
            key = row["code"] or norm_name(row["name"])
            group = groups.setdefault(key, {"name": row["name"], "code": row["code"], "kind": row["kind"],
                                            "count": 0, "programs": set(), "first": row["date"]})
            group["count"] += 1
            group["programs"].add(row["program"])
            group["first"] = min(group["first"], row["date"])
        result = []
        for group in sorted(groups.values(), key=lambda g: (-len(g["programs"]), -g["count"], g["first"])):
            if group["count"] < 2:
                continue
            item = {**group, "programs": sorted(group["programs"]), "move_pct": None, "move_base": ""}
            closes = self._closes(group["code"], trade_date, days=REPEAT_DAYS + 10) if group["code"] else []
            base = [close for day, close in closes if day <= group["first"]]
            if closes and base and closes[-1][0] > group["first"]:
                item["move_pct"] = round((closes[-1][1] / base[-1] - 1) * 100, 1)
                item["move_base"] = f"{group['first']} 종가 대비 {closes[-1][0]} 종가"
            result.append(item)
        return result[:8]

    # 4. Claude parts
    def overview(self, records: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        if self.llm is None or len(records) < 2:
            return {"common": [], "split": []}
        compact = [{"program": record["program"], "outlook": record["analysis"]["outlook"],
                    "claims": record["analysis"]["claims"], "picks": [p["name"] for p in record["analysis"]["picks"]],
                    "warnings": [w["name"] for w in record["analysis"]["warnings"]]} for record in records]
        source = json.dumps(compact, ensure_ascii=False)
        try:
            result = self.llm.complete_json(role="broadcast_overview", model=self.claude_model, system=OVERVIEW_SYSTEM,
                                            user=source, schema=OVERVIEW_SCHEMA)
        except LLMError as exc:
            self.notes.append(f"방송 비교 요약 실패({exc.reason_ko()})")
            return {"common": [], "split": []}
        if self.ledger is not None:
            self.ledger.add("broadcast", "broadcast", result)
        data = result.data
        return {key: [line for line in data.get(key, []) if not unsupported_numbers(line, source)][:3]
                for key in ("common", "split")}

    def _facts(self, pick: Dict[str, Any], trade_date: date, news: List[Dict[str, Any]],
               index_closes: List[Tuple[str, float]]) -> List[str]:
        facts: List[str] = []
        closes = self._closes(pick["code"], trade_date)
        if len(closes) >= 2:
            last_day, last = closes[-1]
            facts.append(f"{last_day} 종가 {last:,.0f}원")
            for sessions in (20, 60):
                if len(closes) > sessions:
                    facts.append(f"최근 {sessions}거래일 주가 {(last / closes[-sessions - 1][1] - 1) * 100:+.1f}%")
            window = [close for _, close in closes[-250:]]
            high = max(window)
            facts.append(f"최근 1년 최고 종가 {high:,.0f}원, 지금은 최고가 대비 {(last / high - 1) * 100:+.1f}%")
            if len(index_closes) > 20:
                facts.append(f"같은 기간 코스피 최근 20거래일 {(index_closes[-1][1] / index_closes[-21][1] - 1) * 100:+.1f}%")
        if self.list_filings is not None:
            try:
                for row in self.list_filings(pick["code"], trade_date)[:8]:
                    facts.append(f"{row.get('date', '')} DART 공시: {row.get('title', '')}")
            except Exception as exc:
                logger.info("Filing list failed for a broadcast pick: %s", type(exc).__name__)
        for item in news:
            text = " ".join([item.get("title", "")] + list(item.get("summary") or []))
            if pick["name"] and pick["name"] in text:
                facts.append(f"오늘 기사({item.get('outlet', '')}): {text[:300]}")
        return facts

    def check(self, picks: List[Dict[str, Any]], repeated: List[Dict[str, Any]], trade_date: date,
              news: List[Dict[str, Any]]) -> None:
        """Adds pick["check"] for at most max_checks stock picks. Mutates picks."""
        if self.llm is None or self.max_checks <= 0:
            return
        checked = self._load("checks.json", {})
        recent = (trade_date - timedelta(days=RECHECK_DAYS - 1)).isoformat()
        counts = {item["code"]: item["count"] for item in repeated if item["code"]}
        candidates, seen = [], set()
        for pick in picks:
            if pick["kind"] != "stock" or not pick["code"] or pick["code"] in seen:
                continue
            seen.add(pick["code"])
            # A check made before the per-claim format (2026-12-12) is redone rather than shown in the old shape.
            if checked.get(pick["code"], {}).get("date", "") >= recent and "claims" in checked[pick["code"]]:
                old = checked[pick["code"]]
                pick["check"] = {**old, "verdict": OLD_VERDICTS.get(old.get("verdict", ""), old.get("verdict", "")),
                                 "reused": True}
                continue
            candidates.append(pick)
        candidates.sort(key=lambda p: (-counts.get(p["code"], 1), not p["has_numbers"], TONES.index(p["tone"])))
        index_closes = self._closes("KS11", trade_date) if candidates else []
        for pick in candidates[: self.max_checks]:
            facts = self._facts(pick, trade_date, news, index_closes)
            if not facts:
                pick["check"] = {"verdict": "확인 못 함", "claims": [], "lines": [], "watch": "", "facts": [],
                                 "date": trade_date.isoformat(), "note": "자료를 가져오지 못함"}
                continue
            numbered = [f"F{i}. {fact}" for i, fact in enumerate(facts, 1)]
            user = (f"종목: {pick['name']}\n방송 주장({pick['program']}, {pick['speaker']}): {pick['claim']}\n"
                    f"방송이 든 근거: {pick['basis'] or '없음'}\n조건: {pick['condition'] or '없음'}\n\n자료:\n"
                    + "\n".join(numbered))
            try:
                result = self.llm.complete_json(role="broadcast_check", model=self.claude_model, system=CHECK_SYSTEM,
                                                user=user, schema=CHECK_SCHEMA)
            except LLMError as exc:
                self.notes.append(f"AI 확인 의견 실패: {pick['name']}({exc.reason_ko()})")
                continue
            if self.ledger is not None:
                self.ledger.add("broadcast", pick["code"], result)
            pick["check"] = {**parse_check(result.data, numbered, pick), "date": trade_date.isoformat(),
                             "transcript": pick.get("transcript", "")}
            checked[pick["code"]] = pick["check"]
        if self.dry_run:
            return
        self._save("checks.json", {code: item for code, item in checked.items()
                                   if item.get("date", "") >= (trade_date - timedelta(days=60)).isoformat()})

    # all together
    def run(self, trade_date: date, now: datetime, securities: List[Security],
            news: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        self.notes = []
        if not self.gemini_api_key:
            return {"status": "off", "notes": ["방송 요약 꺼짐(Gemini 키 없음)"]}
        records: List[Dict[str, Any]] = []
        budget = {"used": 0}
        for program in self.programs:
            try:
                videos = self.videos_for(program, trade_date, now)
            except Exception as exc:
                logger.warning("Playlist feed failed for %s: %s", program.playlist_id, type(exc).__name__)
                self.notes.append(f"방송 목록 확인 실패: {program.name}")
                continue
            if not videos:
                when = f"장 마감 뒤({program.window[0]}~{program.window[1]})" if program.window else "오늘"
                self.notes.append(f"{program.name}: {when} 재생목록에 올라온 영상이 없어 이번에는 빠짐")
            for video in videos:
                record = self.analyse(program, video, budget, trade_date)
                if record:
                    records.append(self.check_directions(record))
        if not records:
            return {"status": "no_videos", "date": trade_date.isoformat(), "programs": [], "notes": self.notes}

        rows = self.update_ledger(records, trade_date)
        repeated = self.repeated(rows, trade_date)
        code_by_name = {norm_name(row["name"]): row["code"] for row in rows if row["date"] == trade_date.isoformat()}
        today_picks, warnings = [], []
        for record in records:
            speakers = record["analysis"]["speakers"]
            for pick in record["analysis"]["picks"]:
                today_picks.append({**pick, "code": pick["code"] or code_by_name.get(norm_name(pick["name"]), ""),
                                    "program": record["program"], "affiliation": affiliation_of(pick["speaker"], speakers),
                                    "video_id": record["video_id"],
                                    "transcript": "자막과 대조함" if record.get("direction_check") == "확인" else "",
                                    "link": time_link(record["video_id"], pick["time"])})
            for warning in record["analysis"]["warnings"]:
                warnings.append({**warning, "program": record["program"],
                                 "link": time_link(record["video_id"], warning["time"])})
        self.check(today_picks, repeated, trade_date, news or [])
        numbers = [{**row, "program": record["program"], "link": time_link(record["video_id"], row["time"])}
                   for record in records for row in record["analysis"]["numbers_to_check"]]
        return {
            "status": "ok",
            "date": trade_date.isoformat(),
            "overview": {**self.overview(records), "numbers": numbers[:6]},
            "holdings": self.holdings(records, securities),
            "picks": {"today": today_picks, "repeated": repeated, "warnings": warnings},
            "programs": [_program_view(record) for record in records],
            "notes": self.notes,
        }


def _program_view(record: Dict[str, Any]) -> Dict[str, Any]:
    analysis, video_id = record["analysis"], record["video_id"]
    speakers = analysis["speakers"]
    return {
        "program": record["program"], "channel": record.get("channel", ""), "title": record["title"],
        "url": record["url"], "published": record["published"], "clipped_minutes": record.get("clipped_minutes", 0),
        "source": record.get("source", "영상"),
        "speakers": speakers, "outlook": analysis["outlook"], "sectors": analysis["sectors"],
        "claims": [{**claim, "affiliation": affiliation_of(claim["speaker"], speakers),
                    "link": time_link(video_id, claim["time"])} for claim in analysis["claims"]],
        "charts": [{**chart, "link": time_link(video_id, chart["time"])} for chart in analysis["charts"]],
    }


# -- outputs ----------------------------------------------------------------------------------
def holding_text(digest: Dict[str, Any], security: Security) -> Optional[str]:
    """Plain lines for one watchlist stock (the text report's 참고 box)."""
    if digest.get("status") != "ok":
        return None
    mentions = digest.get("holdings", {}).get(security.key) or []
    if not mentions:
        return "오늘 세 방송에서 언급 없음"
    lines = []
    for item in mentions[:4]:
        who = item["speaker"] + (f"({item['affiliation']})" if item.get("affiliation") else "")
        line = f"{item['program']} · {who}: {item['summary'] or item['stance']}"
        if item.get("basis"):
            line += f" / 근거: {item['basis']}"
        if item.get("time"):
            line += f" ▶{item['time']}"
        lines.append(line)
    return "\n".join(lines)


def check_lines(check: Dict[str, Any]) -> List[str]:
    if not check:
        return []
    head = f"{CHECK_LABEL} ─ {check['verdict']}"
    if check.get("reused"):
        head += f" ({check['date']} 확인)"
    if check.get("claims"):
        lines = [head] + [f"· {item['result']}: {item['claim']}" + (f" ({item['line']})" if item["line"] else "")
                          for item in check["claims"]]
    else:
        lines = [head] + [f"· {line}" for line in check.get("lines", [])]
    if check.get("watch"):
        lines.append(f"· 다음에 볼 것: {check['watch']}")
    if check.get("note"):
        lines.append(f"· {check['note']}")
    return lines


def render_messages(digest: Dict[str, Any], esc: Callable[[str], str]) -> List[str]:
    """Telegram text (used when the PDF cannot be sent)."""
    if digest.get("status") in ("no_videos", "failed") and digest.get("notes"):
        return ["<b>📺 오늘의 방송</b>\n" + "\n".join(f"• {esc(note)}" for note in digest["notes"])]
    if digest.get("status") != "ok":
        return []
    lines = [f"<b>📺 오늘의 방송 · {digest['date']}</b>", "※ 출연자 의견입니다. 판정에는 쓰지 않았습니다."]
    overview = digest.get("overview", {})
    if overview.get("common"):
        lines += ["", "<b>여러 방송이 같이 말한 것</b>"] + [f"• {esc(line)}" for line in overview["common"]]
    if overview.get("split"):
        lines += ["", "<b>의견이 갈린 것</b>"] + [f"• {esc(line)}" for line in overview["split"]]
    picks = digest.get("picks", {})
    if picks.get("today"):
        lines += ["", "<b>🔭 방송이 꼽은 유망 종목·업종</b>"]
        for pick in picks["today"][:8]:
            who = pick["speaker"] + (f"({pick['affiliation']})" if pick.get("affiliation") else "")
            flag = "" if pick["has_numbers"] else " ⚠근거 숫자 없음"
            lines.append(f"• <b>{esc(pick['name'])}</b> · {esc(pick['program'])} {esc(who)} · {pick['tone']}{flag}")
            lines.append(f"  {esc(pick['claim'])}" + (f" / 근거: {esc(pick['basis'])}" if pick["basis"] else ""))
            lines += [f"  {esc(line)}" for line in check_lines(pick.get("check") or {})]
    if picks.get("repeated"):
        lines += ["", "<b>여러 번 나온 것 (최근 2주)</b>"]
        for item in picks["repeated"]:
            move = f" · 첫 언급 뒤 {item['move_pct']:+.1f}%" if item.get("move_pct") is not None else ""
            lines.append(f"• {esc(item['name'])} {item['count']}회 · {len(item['programs'])}개 방송 · 처음 {item['first']}{move}")
    if picks.get("warnings"):
        lines += ["", "<b>조심하라고 한 것</b>"] + [
            f"• {esc(item['name'])} · {esc(item['program'])}: {esc(item['claim'])}" for item in picks["warnings"][:5]]
    if digest.get("notes"):
        lines += ["", "<i>" + esc(" · ".join(digest["notes"])) + "</i>"]
    messages = ["\n".join(lines)]
    for program in digest.get("programs", []):
        body = [f"<b>📺 {esc(program['program'])}</b> · {esc(program['title'])}", program["url"]]
        body += [f"• {esc(line)}" for line in program["outlook"]]
        for claim in program["claims"][:5]:
            who = claim["speaker"] + (f"({claim['affiliation']})" if claim.get("affiliation") else "")
            body.append(f"• {esc(who)}: {esc(claim['claim'])}" + (f" ▶{claim['time']}" if claim["time"] else ""))
        messages.append("\n".join(body))
    return messages


# -- default wiring ---------------------------------------------------------------------------
def build_desk(settings: Any, llm: Any = None, ledger: Any = None, dry_run: bool = False) -> BroadcastDesk:
    from .providers.kr_dart import API_BASE, DartProvider
    from .providers.kr_price import regular_reader

    dart = DartProvider(settings.dart_api_key) if settings.dart_api_key else None
    names: Dict[str, str] = {}

    def resolve(name: str) -> str:
        if dart is None:
            return ""
        if not names:
            for node in dart._corp_index().iter("list"):
                code = (node.findtext("stock_code") or "").strip()
                if code:
                    names[norm_name(node.findtext("corp_name") or "")] = code
        return names.get(norm_name(name), "")

    def filings(code: str, trade_date: date) -> List[Dict[str, str]]:
        if dart is None:
            return []
        from .providers.base import RunContext

        ctx = RunContext(market="KR", trade_date=trade_date, prev_trade_date=trade_date, cutoff=datetime.now(KST),
                         collected_at="", state={"watch_codes": [code]})
        corp = dart._corp_code(code, ctx)
        if not corp:
            return []
        response = requests.get(f"{API_BASE}/list.json", timeout=15, params={
            "crtfc_key": settings.dart_api_key, "corp_code": corp, "page_count": 20,
            "bgn_de": (trade_date - timedelta(days=90)).strftime("%Y%m%d"), "end_de": trade_date.strftime("%Y%m%d")})
        payload = response.json()
        return [{"date": f"{row['rcept_dt'][:4]}-{row['rcept_dt'][4:6]}-{row['rcept_dt'][6:]}", "title": row["report_nm"]}
                for row in payload.get("list") or [] if row.get("rcept_dt") and row.get("report_nm")]

    return BroadcastDesk(
        data_dir=settings.data_dir, gemini_api_key=settings.gemini_api_key, gemini_model=settings.broadcast_model,
        programs=parse_programs(settings.broadcast_programs), llm=llm, claude_model=settings.analysis_model,
        ledger=ledger, max_checks=settings.broadcast_max_checks, daily_minutes=settings.broadcast_daily_minutes,
        max_video_minutes=settings.broadcast_max_video_minutes, dry_run=dry_run,
        monthly_tokens=settings.broadcast_monthly_tokens,
        price_reader=regular_reader, resolve_code=resolve,
        list_filings=filings,
    )
