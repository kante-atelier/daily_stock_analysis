# -*- coding: utf-8 -*-
"""OpenDART disclosures (official FSS API, needs DART_API_KEY).

Each filing becomes an EVENT card. Corrections are linked to the filing they
correct, and "decision" / "result" filings are tagged as separate stages so
the same news is not counted twice.
"""

from __future__ import annotations

import html
import io
import logging
import re
import zipfile
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

import requests

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic
from .base import ALLOWED, Provider, RunContext, UsageRights

logger = logging.getLogger(__name__)

API_BASE = "https://opendart.fss.or.kr/api"
VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"
LOOKBACK_DAYS = 30
TIMEOUT = 20
_NO_DATA = "013"
_AUTH_ERRORS = {"010", "011", "012", "901"}
_CORRECTION_RE = re.compile(r"^\s*\[(?:기재정정|첨부정정|첨부추가|변경등록|발행조건확정|정정[^\]]*)\]\s*")
_BRACKET_RE = re.compile(r"^\s*\[[^\]]*\]\s*")

# (category, keywords, important). First match wins; order matters.
_CATEGORIES: Tuple[Tuple[str, Tuple[str, ...], bool], ...] = (
    ("거래정지", ("매매거래정지", "거래정지"), True),
    ("증자·감자", ("유상증자", "무상증자", "감자결정", "유무상증자"), True),
    ("주식연계사채", ("전환사채", "신주인수권부사채", "교환사채"), True),
    ("자사주", ("자기주식", "주식소각"), True),
    ("잠정실적", ("잠정)실적", "잠정실적", "실적등에대한전망"), True),
    ("합병·분할", ("합병", "분할", "영업양수", "영업양도", "주식교환"), True),
    ("공급계약", ("단일판매", "공급계약"), True),
    ("배당", ("배당",), False),
    ("정기보고서", ("사업보고서", "반기보고서", "분기보고서"), False),
    ("지분변동", ("소유상황보고서", "대량보유상황보고서", "최대주주"), False),
)

HttpGet = Callable[..., Any]


def classify(title: str) -> Tuple[str, bool, str]:
    """Return (category, important, stage) for a filing title."""
    compact = title.replace(" ", "")
    category, important = "기타", False
    for name, keywords, flag in _CATEGORIES:
        if any(keyword in compact for keyword in keywords):
            category, important = name, flag
            break
    if "결과보고서" in compact or "종료" in compact:
        stage = "완료"
    elif "결정" in compact:
        stage = "결정"
    else:
        stage = ""
    return category, important, stage


def split_correction(title: str) -> Tuple[bool, str]:
    """Return (is_correction, base_title_without_bracket_prefixes)."""
    is_correction = bool(_CORRECTION_RE.match(title))
    base = title
    while _BRACKET_RE.match(base):
        base = _BRACKET_RE.sub("", base, count=1)
    return is_correction, base.strip()


class DartProvider(Provider):
    name = "OpenDART"
    rights = UsageRights(
        redistribute=ALLOWED, basis="금융감독원 전자공시 공개 API. 공시 제목·접수번호·링크를 쓰고, 본문은 원문 대조에만 사용"
    )

    def __init__(self, api_key: str, http_get: Optional[HttpGet] = None):
        self._key = api_key
        self._get = http_get or requests.get

    def supports(self, topic: Topic) -> bool:
        return topic == Topic.DISCLOSURE

    # -- original document -----------------------------------------------------
    def original_text(self, card: EvidenceCard) -> Optional[str]:
        """Plain text of the filing body (document.xml), tags removed."""
        if not self._key or not card.doc_id:
            return None
        try:
            response = self._get(
                f"{API_BASE}/document.xml", params={"crtfc_key": self._key, "rcept_no": card.doc_id}, timeout=60
            )
            response.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                parts = [archive.read(name) for name in sorted(archive.namelist())]
        except Exception as exc:  # bad key answers with an error document instead of a zip
            logger.warning("DART document fetch failed: %s", type(exc).__name__)
            return None
        texts = []
        for raw in parts:
            try:
                body = raw.decode("utf-8")
            except UnicodeDecodeError:
                body = raw.decode("cp949", errors="replace")
            texts.append(html.unescape(re.sub(r"<[^>]+>", " ", body)))
        text = re.sub(r"[ \t\r\f\v]+", " ", "\n".join(texts))
        return re.sub(r"\n\s*\n+", "\n", text).strip() or None

    # -- corp code -----------------------------------------------------------
    def _corp_code(self, stock_code: str, ctx: RunContext) -> str:
        cache: Dict[str, str] = ctx.state.setdefault("dart_corp_codes", {})
        if stock_code in cache:
            return cache[stock_code]
        response = self._get(f"{API_BASE}/corpCode.xml", params={"crtfc_key": self._key}, timeout=60)
        response.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            root = ET.fromstring(archive.read(archive.namelist()[0]))
        wanted = set(ctx.state.get("watch_codes") or [stock_code]) | {stock_code}
        for node in root.iter("list"):
            code = (node.findtext("stock_code") or "").strip()
            if code in wanted:
                cache[code] = (node.findtext("corp_code") or "").strip()
        return cache.get(stock_code, "")

    # -- fetch ---------------------------------------------------------------
    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        if topic != Topic.DISCLOSURE or security is None:
            return self._result(topic, DataStatus.UNSUPPORTED)
        if not self._key:
            return self._result(topic, DataStatus.NO_PERMISSION, detail="DART_API_KEY 미설정")
        try:
            corp_code = self._corp_code(security.code, ctx)
        except zipfile.BadZipFile:
            # With a bad key DART answers with an error document instead of a zip.
            return self._result(topic, DataStatus.NO_PERMISSION, detail="회사코드 파일 거부(키 확인 필요)")
        except Exception as exc:
            logger.warning("DART corp code lookup failed: %s", type(exc).__name__)
            return self._result(topic, DataStatus.FETCH_FAILED, detail=type(exc).__name__)
        if not corp_code:
            return self._result(topic, DataStatus.FETCH_FAILED, detail="회사코드 없음")

        params = {
            "crtfc_key": self._key,
            "corp_code": corp_code,
            "bgn_de": (ctx.trade_date - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d"),
            "end_de": ctx.trade_date.strftime("%Y%m%d"),
            "page_no": 1,
            "page_count": 100,
        }
        try:
            response = self._get(f"{API_BASE}/list.json", params=params, timeout=TIMEOUT)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            logger.warning("DART list failed for %s: %s", security.code, type(exc).__name__)
            return self._result(topic, DataStatus.FETCH_FAILED, detail=type(exc).__name__)

        status = str(payload.get("status", ""))
        if status == _NO_DATA:
            return self._result(topic, DataStatus.NO_EVENT, detail=f"최근 {LOOKBACK_DAYS}일 공시 없음")
        if status in _AUTH_ERRORS:
            return self._result(topic, DataStatus.NO_PERMISSION, detail=f"DART 상태 {status}")
        if status != "000":
            return self._result(topic, DataStatus.FETCH_FAILED, detail=f"DART 상태 {status}")

        cards = self._cards(payload.get("list") or [], security, ctx)
        new_cards = [card for card in cards if card.is_new]
        if not new_cards:
            return self._result(topic, DataStatus.NO_EVENT, detail="새 공시 없음")
        return self._result(topic, DataStatus.OK, new_cards)

    def _cards(self, rows: List[Dict[str, Any]], security: Security, ctx: RunContext) -> List[EvidenceCard]:
        # rcept_no -> trade date it was first reported on. A filing stays "new"
        # for the whole trade date it first appeared, so a same-day re-run
        # produces the same report.
        seen: Dict[str, str] = dict(ctx.state.setdefault("dart_seen", {}).get(security.code, {}))
        today = ctx.trade_date.isoformat()
        floor = ctx.prev_trade_date.strftime("%Y%m%d")
        rows = sorted(rows, key=lambda row: str(row.get("rcept_no", "")))
        by_base: Dict[str, str] = {}
        cards: List[EvidenceCard] = []
        for row in rows:
            rcept_no = str(row.get("rcept_no", "")).strip()
            title = str(row.get("report_nm", "")).strip()
            rcept_dt = str(row.get("rcept_dt", "")).strip()
            if not rcept_no or not title or len(rcept_dt) != 8:
                continue
            is_correction, base = split_correction(title)
            revision_of = by_base.get(base, "") if is_correction else ""
            by_base[base] = rcept_no
            category, important, stage = classify(base)
            day = f"{rcept_dt[:4]}-{rcept_dt[4:6]}-{rcept_dt[6:]}"
            label = f"{security.name} 공시({category})"
            if is_correction:
                label += " 정정"
            cards.append(
                EvidenceCard(
                    security=security.key,
                    topic=Topic.DISCLOSURE.value,
                    metric=f"disclosure:{rcept_no}",
                    label=label,
                    unit="EVENT",
                    kind="event",
                    text=title,
                    as_of=day,
                    published_at=day,
                    published_precision="date",
                    collected_at=ctx.collected_at,
                    source=self.name,
                    source_url=VIEWER_URL.format(rcept_no=rcept_no),
                    doc_id=rcept_no,
                    revision_of=revision_of,
                    category=category,
                    stage=stage,
                    important=important,
                    is_new=seen.get(rcept_no, today) == today and rcept_dt >= floor,
                    note=f"제출인 {row.get('flr_nm', '')}".strip(),
                )
            )
        for card in cards:
            seen.setdefault(card.doc_id, today)
        ctx.state["dart_seen"][security.code] = dict(sorted(seen.items())[-300:])
        return cards
