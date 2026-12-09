# -*- coding: utf-8 -*-
"""Per-stock special tracking: free official industry indicators (Topic.SECTOR).

Now: US EIA daily spot prices (API v2, free key EIA_API_KEY) for the oil
names - Brent, WTI and a New York Harbor 3-2-1 crack spread computed by code
as a stand-in for the Asian refining margin, which has no free official daily
series. What a stock's owner asked for but has no free automatic source is
listed in tracking_profile.json ("untracked") and shown in the note instead.

EIA publishes daily values once a week, so the latest value is often a few
days old; every card carries its own date.

Monthly Korean statistics (관세청 수출입, KOSIS) come from monthly.py and are
merged into the same answer, so one stock's box shows all of its indicators.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic
from ..tracking import Profiles
from .base import ALLOWED, Provider, RunContext, UsageRights
from .monthly import DENIED, NO_KEY, MonthlyStats

logger = logging.getLogger(__name__)

EIA_URL = "https://api.eia.gov/v2/petroleum/pri/spt/data/"
EIA_PAGE = "https://www.eia.gov/dnav/pet/pet_pri_spt_s1_d.htm"
TIMEOUT = 20
ROWS = 15
GALLONS_PER_BARREL = 42.0

# series id -> (label, unit)
SERIES: Dict[str, Tuple[str, str]] = {
    "RBRTE": ("브렌트유 현물(유럽)", "USD_PER_BBL"),
    "RWTC": ("WTI 현물(미국 쿠싱)", "USD_PER_BBL"),
    "EER_EPMRU_PF4_Y35NY_DPG": ("뉴욕항 휘발유 현물", "USD_PER_GAL"),
    "EER_EPD2DXL0_PF4_Y35NY_DPG": ("뉴욕항 초저유황 경유 현물", "USD_PER_GAL"),
}
CRACK = "CRACK_NYH_321"
CRACK_INPUTS = ("RBRTE", "EER_EPMRU_PF4_Y35NY_DPG", "EER_EPD2DXL0_PF4_Y35NY_DPG")
CRACK_LABEL = "뉴욕항 3-2-1 정제마진(대용치)"
CRACK_FORMULA = "(휘발유 2배럴 + 경유 1배럴) ÷ 3 − 브렌트유 1배럴 (갤런 가격 × 42)"

HttpGet = Callable[..., Any]


class SectorProvider(Provider):
    name = "미국 EIA"
    rights = UsageRights(redistribute=ALLOWED, basis="미국 에너지정보청·관세청·KOSIS 공개 데이터(출처 표시)")

    def __init__(self, profiles: Profiles, api_key: str, http_get: Optional[HttpGet] = None,
                 customs_key: str = "", kosis_key: str = ""):
        self._profiles = profiles
        self._key = api_key
        self._get = http_get or requests.get
        self._monthly = MonthlyStats(customs_key, kosis_key, http_get=self._get)
        self._rows: Dict[str, List[Tuple[str, float]]] = {}  # per run: series -> [(date, value)] newest first
        self._failed: Dict[str, str] = {}

    def supports(self, topic: Topic) -> bool:
        return topic == Topic.SECTOR

    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        if topic != Topic.SECTOR or security is None:
            return self._result(topic, DataStatus.UNSUPPORTED)
        profile = self._profiles.get(security.code)
        untracked = "; ".join(item.get("item", "") for item in profile.untracked if item.get("item"))
        if not (profile.eia or profile.customs or profile.kosis):
            return self._result(topic, DataStatus.UNSUPPORTED, detail=f"무료 자동 자료 없음: {untracked}" if untracked else "")
        cards: List[EvidenceCard] = []
        problems: List[str] = []
        denied = 0  # parts that failed only for want of (or a refused) key
        if profile.eia and not self._key:
            problems.append(f"미국 EIA: {NO_KEY}(EIA_API_KEY)")
            denied += 1
        elif profile.eia:
            for series in profile.eia:
                made = self._crack_cards(security, ctx) if series == CRACK else self._series_cards(series, security, ctx)
                if made:
                    cards.extend(made)
                else:
                    label = CRACK_LABEL if series == CRACK else SERIES.get(series, (series, ""))[0]
                    problems.append(f"{label}: {self._failed.get(series, '값 없음')}")
                    denied += "거부" in self._failed.get(series, "")
        for made, missing in (self._monthly.customs_cards(profile.customs, security, ctx),
                              self._monthly.kosis_cards(profile.kosis, security, ctx)):
            cards.extend(made)
            problems.extend(missing)
            denied += sum(1 for line in missing if NO_KEY in line or DENIED in line)
        if not cards:
            status = DataStatus.NO_PERMISSION if problems and denied == len(problems) else DataStatus.FETCH_FAILED
            return self._result(topic, status, detail="; ".join(problems))
        return self._result(topic, DataStatus.OK, cards, detail="; ".join(problems))

    # -- data ------------------------------------------------------------------
    def _series(self, series: str) -> List[Tuple[str, float]]:
        if series in self._rows or series in self._failed:
            return self._rows.get(series, [])
        params = {
            "api_key": self._key, "frequency": "daily", "data[0]": "value", "facets[series][]": series,
            "sort[0][column]": "period", "sort[0][direction]": "desc", "offset": 0, "length": ROWS,
        }
        try:
            response = self._get(EIA_URL, params=params, timeout=TIMEOUT)
            if getattr(response, "status_code", 200) in (401, 403):
                self._failed[series] = "키 거부"
                return []
            response.raise_for_status()
            data = (response.json().get("response") or {}).get("data") or []
        except Exception as exc:
            logger.warning("EIA fetch failed for %s: %s", series, type(exc).__name__)
            self._failed[series] = "조회 실패"
            return []
        rows: List[Tuple[str, float]] = []
        for row in data:
            try:
                rows.append((str(row["period"])[:10], float(row["value"])))
            except (KeyError, TypeError, ValueError):
                continue
        rows.sort(key=lambda item: item[0], reverse=True)
        if not rows:
            self._failed[series] = "값 없음"
        self._rows[series] = rows
        return rows

    def _common(self, security: Security, ctx: RunContext, day: str) -> Dict[str, Any]:
        return dict(
            security=security.key, topic=Topic.SECTOR.value, source=self.name, source_url=EIA_PAGE,
            collected_at=ctx.collected_at, published_at=day, published_precision="date", category="업황 지표",
            is_new=False,  # background indicator, not a new event of the stock
        )

    def _pair_cards(self, metric: str, label: str, unit: str, rows, security, ctx, **extra) -> List[EvidenceCard]:
        day, value = rows[0]
        common = self._common(security, ctx, day)
        cards = [EvidenceCard(metric=metric, label=label, value=value, unit=unit, as_of=day, **common, **extra)]
        if len(rows) >= 2 and rows[1][1]:
            prev_day, prev = rows[1]
            cards.append(
                EvidenceCard(
                    metric=f"{metric}_change", label=f"{label} 직전 관측일 대비", value=(value / prev - 1.0) * 100.0,
                    unit="PCT", signed=True, as_of=day, period=f"{prev_day}~{day}", kind="derived",
                    formula="(최근 값 ÷ 직전 관측값 − 1) × 100", inputs=[metric], **common,
                )
            )
        return cards

    def _series_cards(self, series: str, security: Security, ctx: RunContext) -> List[EvidenceCard]:
        if series not in SERIES:
            self._failed[series] = "알 수 없는 계열"
            return []
        rows = self._series(series)
        if not rows:
            return []
        label, unit = SERIES[series]
        return self._pair_cards(f"sector:{series}", label, unit, rows, security, ctx, note=f"EIA 계열 {series}")

    def _crack_cards(self, security: Security, ctx: RunContext) -> List[EvidenceCard]:
        """3-2-1 crack on days where all three prices exist (newest first)."""
        series_rows = [dict(self._series(series)) for series in CRACK_INPUTS]
        if not all(series_rows):
            self._failed[CRACK] = "재료 가격 없음"
            return []
        brent, gasoline, diesel = series_rows
        days = sorted(set(brent) & set(gasoline) & set(diesel), reverse=True)
        rows = [
            (day, (2 * gasoline[day] * GALLONS_PER_BARREL + diesel[day] * GALLONS_PER_BARREL) / 3 - brent[day])
            for day in days
        ]
        if not rows:
            self._failed[CRACK] = "같은 날 값 없음"
            return []
        crack = self._pair_cards(
            f"sector:{CRACK}", CRACK_LABEL, "USD_PER_BBL", rows[:1], security, ctx, kind="derived",
            formula=CRACK_FORMULA, note="아시아(싱가포르) 정제마진은 무료 공식 일별 자료가 없어 미국 값으로 대신 봄",
        )
        if len(rows) >= 2:
            day, value = rows[0]
            prev_day, prev = rows[1]
            crack.append(
                EvidenceCard(
                    metric=f"sector:{CRACK}_change", label=f"{CRACK_LABEL} 직전 관측일 대비", value=value - prev,
                    unit="USD_PER_BBL", signed=True, as_of=day, period=f"{prev_day}~{day}", kind="derived",
                    formula="최근 값 − 직전 관측값", inputs=[f"sector:{CRACK}"], **self._common(security, ctx, day),
                )
            )
        return crack
