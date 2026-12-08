# -*- coding: utf-8 -*-
"""Bank of Korea ECOS: base rate, USD/KRW, 3-year treasury yield.

Statistic and item codes are fixed here so the same series is read every day.
Verify the codes at https://ecos.bok.or.kr/api/ (통계코드검색) if a series
ever returns "no data".
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Callable, List, Optional

import requests

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic, market_key
from .base import ALLOWED, Provider, RunContext, UsageRights

logger = logging.getLogger(__name__)

API_BASE = "https://ecos.bok.or.kr/api/StatisticSearch"
TIMEOUT = 20
LOOKBACK_DAYS = 21

# (metric, label, stat_code, item_code, unit)
SERIES = (
    ("base_rate", "한국은행 기준금리", "722Y001", "0101000", "PCT"),
    ("usdkrw", "원/달러 환율(매매기준율)", "731Y001", "0000001", "KRW_PER_USD"),
    ("ktb_3y", "국고채 3년 금리", "817Y002", "010200000", "PCT"),
)


class EcosProvider(Provider):
    name = "한국은행 ECOS"
    rights = UsageRights(redistribute=ALLOWED, basis="한국은행 공개 통계 API")

    def __init__(self, api_key: str, http_get: Optional[Callable[..., Any]] = None):
        self._key = api_key
        self._get = http_get or requests.get

    def supports(self, topic: Topic) -> bool:
        return topic == Topic.MACRO

    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        if topic != Topic.MACRO:
            return self._result(topic, DataStatus.UNSUPPORTED)
        if not self._key:
            return self._result(topic, DataStatus.NO_PERMISSION, detail="ECOS_API_KEY 미설정")
        cards: List[EvidenceCard] = []
        problems: List[str] = []
        denied = False
        for metric, label, stat, item, unit in SERIES:
            try:
                rows = self._rows(stat, item, ctx)
            except PermissionError as exc:
                denied = True
                problems.append(f"{label}: {exc}")
                continue
            except Exception as exc:
                logger.warning("ECOS fetch failed for %s: %s", stat, type(exc).__name__)
                problems.append(f"{label}: 조회 실패")
                continue
            if not rows:
                problems.append(f"{label}: 최근 값 없음")
                continue
            cards.extend(self._series_cards(metric, label, unit, stat, item, rows, ctx))
        if cards:
            return self._result(topic, DataStatus.OK, cards, detail="; ".join(problems))
        status = DataStatus.NO_PERMISSION if denied else DataStatus.FETCH_FAILED
        return self._result(topic, status, detail="; ".join(problems))

    def _rows(self, stat: str, item: str, ctx: RunContext) -> List[dict]:
        start = (ctx.trade_date - timedelta(days=LOOKBACK_DAYS)).strftime("%Y%m%d")
        end = ctx.trade_date.strftime("%Y%m%d")
        url = f"{API_BASE}/{self._key}/json/kr/1/100/{stat}/D/{start}/{end}/{item}"
        response = self._get(url, timeout=TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        if "StatisticSearch" in payload:
            rows = payload["StatisticSearch"].get("row") or []
            return sorted(rows, key=lambda row: str(row.get("TIME", "")))
        code = str((payload.get("RESULT") or {}).get("CODE", ""))
        if code == "INFO-200":  # no rows in the window
            return []
        if code.startswith("INFO-100") or "인증" in str((payload.get("RESULT") or {}).get("MESSAGE", "")):
            raise PermissionError(f"ECOS {code}")
        raise RuntimeError(f"ECOS {code or 'unknown response'}")

    def _series_cards(self, metric, label, unit, stat, item, rows, ctx: RunContext) -> List[EvidenceCard]:
        def parse(row):
            time = str(row.get("TIME", ""))
            return f"{time[:4]}-{time[4:6]}-{time[6:8]}", float(str(row.get("DATA_VALUE", "")).replace(",", ""))

        try:
            latest_day, latest = parse(rows[-1])
        except ValueError:
            return []
        common = dict(
            security=market_key(ctx.market),
            topic=Topic.MACRO.value,
            source=self.name,
            source_url="https://ecos.bok.or.kr/",
            collected_at=ctx.collected_at,
            published_at=latest_day,
            published_precision="date",
            note=f"통계표 {stat} 항목 {item}",
        )
        cards = [EvidenceCard(metric=metric, label=label, value=latest, unit=unit, as_of=latest_day, **common)]
        if len(rows) >= 2:
            try:
                prev_day, prev = parse(rows[-2])
            except ValueError:
                return cards
            change_unit = "PCT_POINT" if unit == "PCT" else unit
            cards.append(
                EvidenceCard(
                    metric=f"{metric}_change",
                    label=f"{label} 직전 관측일 대비 변화",
                    value=latest - prev,
                    unit=change_unit,
                    signed=True,
                    as_of=latest_day,
                    period=f"{prev_day}~{latest_day}",
                    kind="derived",
                    formula="최근 값 − 직전 관측값",
                    inputs=[metric],
                    **common,
                )
            )
        return cards
