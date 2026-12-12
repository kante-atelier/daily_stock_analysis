# -*- coding: utf-8 -*-
"""KRX KIND: trading halts, administrative issues, investment warning/risk.

KIND has no official API, so this reads the public list pages. It fails
closed: a page that does not look like the expected table is FETCH_FAILED,
never "no event". Any hit puts the stock's verdict on hold.
"""

from __future__ import annotations

import html
import logging
import re
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

import requests

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic
from .base import ALLOWED, UNCLEAR, Provider, RunContext, UsageRights

logger = logging.getLogger(__name__)

BASE = "https://kind.krx.co.kr/investwarn"
TIMEOUT = 20
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://kind.krx.co.kr/"}
_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_HEADER_MARK = "종목명"  # present in the table's summary attribute or header row
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _page_specs(ctx: RunContext) -> List[Dict[str, Any]]:
    start = (ctx.trade_date - timedelta(days=30)).isoformat()
    end = ctx.trade_date.isoformat()
    paging = {"currentPageSize": "3000", "pageIndex": "1", "marketType": "", "searchCorpName": ""}

    def warn(menu_index: str, forward: str) -> Dict[str, str]:
        return {
            "method": "investattentwarnriskySub",
            "menuIndex": menu_index,
            "forward": forward,
            "startDate": start,
            "endDate": end,
            "orderMode": "4",
            "orderStat": "D",
            **paging,
        }

    return [
        {
            "category": "매매거래정지",
            "url": f"{BASE}/tradinghaltissue.do",
            # This list answers with an empty body unless marketType is "0" (all markets).
            "data": {"method": "searchTradingHaltIssueSub", "forward": "tradinghaltissue_sub", **paging, "marketType": "0"},
        },
        {
            "category": "관리종목",
            "url": f"{BASE}/adminissue.do",
            "data": {"method": "searchAdminIssueSub", "forward": "adminissue_sub", **paging},
        },
        {
            "category": "투자경고",
            "url": f"{BASE}/investattentwarnrisky.do",
            "data": warn("2", "invstwarnisu_sub"),
            "has_release_date": True,
        },
        {
            "category": "투자위험",
            "url": f"{BASE}/investattentwarnrisky.do",
            "data": warn("3", "invstriskisu_sub"),
            "has_release_date": True,
        },
    ]


def still_active(cells: List[str], trade_day: str) -> bool:
    """Warning lists keep released rows; the last cell is the release date or "-"."""
    released = cells[-1].strip()
    return not _DATE_RE.match(released) or released > trade_day


def parse_rows(page: str) -> Optional[List[List[str]]]:
    """Return table rows as cell texts, or None when the page is not the table."""
    if _HEADER_MARK not in page or "<table" not in page.lower():
        return None
    rows: List[List[str]] = []
    for raw_row in _ROW_RE.findall(page):
        cells = [html.unescape(_TAG_RE.sub("", cell)).strip() for cell in _CELL_RE.findall(raw_row)]
        cells = [re.sub(r"\s+", " ", cell) for cell in cells]
        if cells:
            rows.append(cells)
    return rows


class KindProvider(Provider):
    name = "KRX KIND"
    rights = UsageRights(
        redistribute=UNCLEAR, ai_input=ALLOWED, basis="거래소 공개 목록의 개인 조회. 지정 여부만 사용"
    )

    def __init__(self, http_post: Optional[Callable[..., Any]] = None):
        self._post = http_post or requests.post

    def supports(self, topic: Topic) -> bool:
        return topic == Topic.MARKET_ALERT

    def _load(self, ctx: RunContext) -> Dict[str, Optional[List[List[str]]]]:
        """Fetch each list once per run and share it across stocks."""
        cache = ctx.state.setdefault("_kind_pages", {})
        if cache:
            return cache
        for spec in _page_specs(ctx):
            try:
                response = self._post(spec["url"], data=spec["data"], headers=HEADERS, timeout=TIMEOUT)
                response.raise_for_status()
                rows = parse_rows(response.text)
                if rows is not None and spec.get("has_release_date"):
                    rows = [cells for cells in rows if still_active(cells, ctx.trade_date.isoformat())]
                cache[spec["category"]] = rows
            except Exception as exc:
                logger.warning("KIND fetch failed for %s: %s", spec["url"], type(exc).__name__)
                cache[spec["category"]] = None
        return cache

    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        if topic != Topic.MARKET_ALERT or security is None:
            return self._result(topic, DataStatus.UNSUPPORTED)
        pages = self._load(ctx)
        failed = [category for category, rows in pages.items() if rows is None]
        cards: List[EvidenceCard] = []
        for category, rows in pages.items():
            for cells in rows or []:
                if security.name not in cells:
                    continue
                cards.append(
                    EvidenceCard(
                        security=security.key,
                        topic=Topic.MARKET_ALERT.value,
                        metric=f"alert:{category}",
                        label=f"{security.name} {category} 지정",
                        unit="EVENT",
                        kind="event",
                        text=f"{category}: " + " / ".join(cell for cell in cells if cell),
                        as_of=ctx.trade_date.isoformat(),
                        collected_at=ctx.collected_at,
                        source=self.name,
                        source_url="https://kind.krx.co.kr/",
                        category=category,
                        important=True,
                    )
                )
        if cards:
            detail = f"일부 목록 조회 실패: {', '.join(failed)}" if failed else ""
            return self._result(topic, DataStatus.OK, cards, detail=detail)
        if failed:
            return self._result(topic, DataStatus.FETCH_FAILED, detail=f"조회 실패: {', '.join(failed)}")
        return self._result(topic, DataStatus.NO_EVENT, detail="거래정지·관리·투자경고·투자위험 목록에 없음")
