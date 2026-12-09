# -*- coding: utf-8 -*-
"""Monthly official statistics for per-stock special tracking (Topic.SECTOR).

Two free Korean sources, both monthly:

* 관세청 품목별 수출입실적 (data.go.kr, ``DATA_GO_KR_KEY``) - exports or imports
  of one HS code, e.g. memory chips (854232) or crude oil (2709). Updated about
  the 15th of each month for the month before. The API has no release date, so
  the card carries the date Merlin first saw that month ("처음 확인").
* KOSIS 통계표 (``KOSIS_API_KEY``) - e.g. 광공업생산지수 by industry. The
  response carries LST_CHN_DE (last change date), shown as the release date.

What to fetch is written per stock in tracking_profile.json ("customs" and
"kosis"). These numbers are background for the special tracking box only:
they are observed cards, never events, so they cannot trigger a verdict. A
card is marked new (is_new) only on the day a new month first appears.
"""

from __future__ import annotations

import logging
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote

from ..models import EvidenceCard, Security, Topic
from .base import RunContext

logger = logging.getLogger(__name__)

CUSTOMS_URL = "https://apis.data.go.kr/1220000/Itemtrade/getItemtradeList"
CUSTOMS_PAGE = "https://www.data.go.kr/data/15101609/openapi.do"
CUSTOMS_SOURCE = "관세청 수출입실적"
KOSIS_URL = "https://kosis.kr/openapi/Param/statisticsParameterData.do"
KOSIS_PAGE = "https://kosis.kr/statHtml/statHtml.do?orgId={org}&tblId={tbl}"
KOSIS_SOURCE = "KOSIS"
TIMEOUT = 20
BARRELS_PER_TON = 7.33  # average crude, used only for the per-barrel conversion
SEEN_KEY = "monthly_seen"
DENIED = "키 거부"
NO_KEY = "키 없음"
FIRST_SEEN = "first_seen"  # published_precision: the date Merlin first saw the month, not a release date

HttpGet = Callable[..., Any]
Month = Tuple[str, Dict[str, float]]  # ("2026-10", fields)


def _month_shift(year: int, month: int, delta: int) -> Tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _yymm(year: int, month: int) -> str:
    return f"{year:04d}{month:02d}"


def _codes(item: Dict[str, Any]) -> List[str]:
    """HS codes of a customs entry: "854232" or ["854232", "8473304060"]."""
    raw = item.get("hs", "")
    return [str(code).strip() for code in (raw if isinstance(raw, list) else [raw]) if str(code).strip()]


def _float(value: Any) -> Optional[float]:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


class MonthlyStats:
    """Fetches and caches monthly series for one run; builds tracking cards."""

    def __init__(self, customs_key: str = "", kosis_key: str = "", http_get: Optional[HttpGet] = None):
        # data.go.kr shows an "encoding" key with %2B etc.; requests encodes again, so decode once.
        self._customs_key = unquote(customs_key) if "%" in customs_key else customs_key
        self._kosis_key = kosis_key
        self._get = http_get
        self._customs: Dict[str, List[Month]] = {}
        self._kosis: Dict[str, List[Month]] = {}
        self._failed: Dict[str, str] = {}

    # -- 관세청 -----------------------------------------------------------------
    def customs_cards(self, items: List[Dict[str, Any]], security: Security,
                      ctx: RunContext) -> Tuple[List[EvidenceCard], List[str]]:
        if not items:
            return [], []
        if not self._customs_key:
            return [], [f"관세청 수출입: {NO_KEY}(DATA_GO_KR_KEY)"]
        cards: List[EvidenceCard] = []
        problems: List[str] = []
        for item in items:
            codes, label = _codes(item), item.get("label", "")
            hs = "+".join(codes)
            months = self._sum_codes(codes, ctx.trade_date)
            # Only finished months: the current month is never complete.
            current = f"{ctx.trade_date.year:04d}-{ctx.trade_date.month:02d}"
            months = [month for month in months if month[0] < current]
            made = self._trade_cards(item, months, security, ctx) if months else []
            if made:
                cards.extend(made)
            else:
                problems.append(f"{label or hs}: {self._failed.get(f'customs:{hs}', '값 없음')}")
        return cards, problems

    def _sum_codes(self, codes: List[str], today: date) -> List[Month]:
        """Several HS codes added up per month (e.g. memory chips + DRAM modules). Months missing in any code drop."""
        series = [dict(self._customs_months(code, today)) for code in codes]
        if not all(series):
            if len(codes) > 1:
                self._failed["customs:" + "+".join(codes)] = "; ".join(
                    f"HS {code} {self._failed.get(f'customs:{code}', '값 없음')}" for code, rows in zip(codes, series) if not rows)
            return []
        shared = set(series[0]).intersection(*series[1:])
        return sorted(((month, {name: sum(rows[month][name] for rows in series) for name in series[0][month]})
                       for month in shared), reverse=True)

    def _customs_months(self, hs: str, today: date) -> List[Month]:
        """Newest first. Two calls of 12 months each (the API allows one year per call).

        Codes longer than 6 digits are asked as their 6-digit parent and filtered, because the
        portal answers 6-digit requests with 10-digit rows (a 10-digit request is untested).
        """
        if hs in self._customs or f"customs:{hs}" in self._failed:
            return self._customs.get(hs, [])
        # month -> HS code -> fields. The portal may answer a 6-digit request with 10-digit sub-codes.
        rows: Dict[str, Dict[str, Dict[str, float]]] = {}
        end_year, end_month = _month_shift(today.year, today.month, -1)
        for block in range(2):
            stop = _month_shift(end_year, end_month, -12 * block)
            start = _month_shift(*stop, -11)
            params = {"serviceKey": self._customs_key, "strtYymm": _yymm(*start), "endYymm": _yymm(*stop),
                      "hsSgn": hs[:6]}
            try:
                response = self._get(CUSTOMS_URL, params=params, timeout=TIMEOUT)
                if getattr(response, "status_code", 200) in (401, 403):
                    self._failed[f"customs:{hs}"] = DENIED
                    return []
                response.raise_for_status()
                root = ET.fromstring(response.content or response.text.encode("utf-8"))
            except Exception as exc:
                logger.warning("Customs fetch failed for %s: %s", hs, type(exc).__name__)
                self._failed[f"customs:{hs}"] = "조회 실패"
                return []
            code = (root.findtext(".//resultCode") or "").strip()
            if code and code not in ("00", "0", "000"):
                message = (root.findtext(".//resultMsg") or "").upper()
                self._failed[f"customs:{hs}"] = DENIED if "KEY" in message or code in ("30", "31", "32") else "조회 실패"
                return []
            if root.find(".//returnAuthMsg") is not None:  # gateway error envelope (bad key)
                self._failed[f"customs:{hs}"] = DENIED
                return []
            for node in root.iter("item"):
                period = (node.findtext("year") or "").strip()
                if len(period) != 7 or period[4] != ".":
                    continue  # the total row ("총계") and anything else that is not a month
                month = period.replace(".", "-")
                row_code = (node.findtext("hsCode") or node.findtext("hsCd") or "").strip()
                if (row_code or len(hs) > 6) and not row_code.startswith(hs):
                    continue  # another item
                fields = {name: _float(node.findtext(name)) or 0.0 for name in ("expDlr", "expWgt", "impDlr", "impWgt")}
                bucket = rows.setdefault(month, {}).setdefault(row_code or hs, {name: 0.0 for name in fields})
                for name, value in fields.items():
                    bucket[name] += value
        merged: Dict[str, Dict[str, float]] = {}
        for month, codes in rows.items():
            # Sum one level only (the most aggregated one present), so a code and its own sub-codes never add up twice.
            level = min(len(code) for code in codes)
            merged[month] = {name: sum(fields[name] for code, fields in codes.items() if len(code) == level)
                             for name in ("expDlr", "expWgt", "impDlr", "impWgt")}
        months = sorted(merged.items(), reverse=True)
        if not months:
            self._failed[f"customs:{hs}"] = "값 없음"
        self._customs[hs] = months
        return months

    def _trade_cards(self, item: Dict[str, Any], months: List[Month], security: Security,
                     ctx: RunContext) -> List[EvidenceCard]:
        hs = "+".join(_codes(item))
        label = item.get("label") or f"HS {hs}"
        flow = "imp" if item.get("flow") == "import" else "exp"
        month, latest = months[0]
        word = "수입" if flow == "imp" else "수출"
        is_new, seen = self._seen(ctx, f"customs:{hs}", month)
        common = dict(
            security=security.key, topic=Topic.SECTOR.value, source=CUSTOMS_SOURCE, source_url=CUSTOMS_PAGE,
            collected_at=ctx.collected_at, published_at=seen, published_precision=FIRST_SEEN, category="월간 통계",
            as_of=month, period=month, is_new=is_new,
        )
        note = f"최근 월 {month} · 멀린 처음 확인 {seen}" + (" · 새 달 자료" if is_new else "")
        metric = f"sector:customs:{hs}:{flow}"
        amount = latest[f"{flow}Dlr"]
        cards = [EvidenceCard(metric=metric, label=f"{label} {word}액(최근 월)", value=amount / 1e8,
                              unit="USD_100M", note=f"관세청 HS {hs} · {note}", **common)]
        year_ago = dict(months).get(f"{int(month[:4]) - 1:04d}-{month[5:]}")
        if year_ago and year_ago[f"{flow}Dlr"]:
            cards.append(EvidenceCard(
                metric=f"{metric}_yoy", label=f"{label} {word}액 작년 같은 달 대비", unit="PCT", signed=True,
                value=(amount / year_ago[f"{flow}Dlr"] - 1.0) * 100.0, kind="derived", inputs=[metric],
                formula="(최근 월 금액 ÷ 작년 같은 달 금액 − 1) × 100", **common,
            ))
        if item.get("unit_price"):
            cards.extend(self._unit_price_cards(metric, label, flow, months, common))
        return cards

    def _unit_price_cards(self, metric: str, label: str, flow: str, months: List[Month],
                          common: Dict[str, Any]) -> List[EvidenceCard]:
        """Per-barrel unit price (amount ÷ net weight, tons converted to barrels) and volume."""
        def per_barrel(fields: Dict[str, float]) -> Optional[float]:
            weight = fields[f"{flow}Wgt"]
            return fields[f"{flow}Dlr"] / (weight / 1000.0 * BARRELS_PER_TON) if weight else None

        month, latest = months[0]
        price = per_barrel(latest)
        cards: List[EvidenceCard] = []
        if price is not None:
            cards.append(EvidenceCard(
                metric=f"{metric}_unit", label=f"{label} 도입 단가(배럴 환산, 최근 월)", value=price,
                unit="USD_PER_BBL", kind="derived", inputs=[metric],
                formula=f"금액 ÷ (순중량 톤 × {BARRELS_PER_TON}배럴)",
                note="톤을 평균 환산계수로 배럴로 바꾼 근사값", **common,
            ))
            if len(months) >= 2:
                prev_month, prev = months[1]
                prev_price = per_barrel(prev)
                if prev_price:
                    cards.append(EvidenceCard(
                        metric=f"{metric}_unit_change", label=f"{label} 도입 단가 전월({prev_month}) 대비",
                        value=(price / prev_price - 1.0) * 100.0, unit="PCT", signed=True, kind="derived",
                        inputs=[f"{metric}_unit"], formula="(최근 월 단가 ÷ 전월 단가 − 1) × 100", **common,
                    ))
        cards.append(EvidenceCard(
            metric=f"{metric}_volume", label=f"{label} 도입량(최근 월)", value=latest[f"{flow}Wgt"] / 1e7,
            unit="TON_10K", note="순중량", **common,
        ))
        return cards

    # -- KOSIS ------------------------------------------------------------------
    def kosis_cards(self, items: List[Dict[str, Any]], security: Security,
                    ctx: RunContext) -> Tuple[List[EvidenceCard], List[str]]:
        if not items:
            return [], []
        if not self._kosis_key:
            return [], [f"KOSIS: {NO_KEY}(KOSIS_API_KEY)"]
        cards: List[EvidenceCard] = []
        problems: List[str] = []
        for item in items:
            key = self._kosis_series_key(item)
            months = self._kosis_months(item)
            made = self._index_cards(item, key, months, security, ctx) if months else []
            if made:
                cards.extend(made)
            else:
                problems.append(f"{item.get('label', key)}: {self._failed.get(key, '값 없음')}")
        return cards, problems

    @staticmethod
    def _kosis_series_key(item: Dict[str, Any]) -> str:
        objs = "/".join(str(value) for value in item.get("obj") or [])
        return f"kosis:{item.get('org', '101')}:{item.get('tbl')}:{objs}:{item.get('itm')}"

    def _kosis_months(self, item: Dict[str, Any]) -> List[Month]:
        key = self._kosis_series_key(item)
        if key in self._kosis or key in self._failed:
            return self._kosis.get(key, [])
        params: Dict[str, Any] = {
            "method": "getList", "apiKey": self._kosis_key, "orgId": item.get("org", "101"), "tblId": item.get("tbl"),
            "itmId": item.get("itm"), "prdSe": "M", "newEstPrdCnt": 13, "format": "json", "jsonVD": "Y",
        }
        for level, code in enumerate(item.get("obj") or [], start=1):
            params[f"objL{level}"] = code
        try:
            response = self._get(KOSIS_URL, params=params, timeout=TIMEOUT)
            if getattr(response, "status_code", 200) in (401, 403):
                self._failed[key] = DENIED
                return []
            response.raise_for_status()
            data = response.json()
        except Exception as exc:
            logger.warning("KOSIS fetch failed for %s: %s", item.get("tbl"), type(exc).__name__)
            self._failed[key] = "조회 실패"
            return []
        if isinstance(data, dict):  # error envelope: {"err": "20", "errMsg": "..."}
            err = str(data.get("err", ""))
            self._failed[key] = DENIED if err in ("10", "11") else f"오류 {err}".strip()
            return []
        months: Dict[str, Dict[str, float]] = {}
        for row in data or []:
            period, value = str(row.get("PRD_DE", "")), _float(row.get("DT"))
            if len(period) != 6 or value is None:
                continue
            changed = str(row.get("LST_CHN_DE", ""))[:10]
            months[f"{period[:4]}-{period[4:]}"] = {"value": value, "changed": changed}  # type: ignore[dict-item]
        ordered = sorted(months.items(), reverse=True)
        if not ordered:
            self._failed[key] = "값 없음"
        self._kosis[key] = ordered
        return ordered

    def _index_cards(self, item: Dict[str, Any], key: str, months: List[Month], security: Security,
                     ctx: RunContext) -> List[EvidenceCard]:
        month, latest = months[0]
        label = item.get("label") or str(item.get("tbl"))
        released = str(latest.get("changed") or "")
        if len(released) == 8 and released.isdigit():
            released = f"{released[:4]}-{released[4:6]}-{released[6:]}"
        is_new, seen = self._seen(ctx, key, month)
        common = dict(
            security=security.key, topic=Topic.SECTOR.value, source=KOSIS_SOURCE,
            source_url=KOSIS_PAGE.format(org=item.get("org", "101"), tbl=item.get("tbl")),
            collected_at=ctx.collected_at, published_at=released or seen, published_precision="date",
            category="월간 통계", as_of=month, period=month, is_new=is_new,
        )
        note = f"최근 월 {month} · 공표(최종 갱신) {released or '미표시'}" + (" · 새 달 자료" if is_new else "")
        metric = f"sector:{key}"
        cards = [EvidenceCard(metric=metric, label=f"{label}(최근 월)", value=float(latest["value"]),
                              unit=item.get("unit", "INDEX"), note=note, **common)]
        year_ago = dict(months).get(f"{int(month[:4]) - 1:04d}-{month[5:]}")
        if year_ago and year_ago["value"]:
            cards.append(EvidenceCard(
                metric=f"{metric}_yoy", label=f"{label} 작년 같은 달 대비", unit="PCT", signed=True,
                value=(float(latest["value"]) / float(year_ago["value"]) - 1.0) * 100.0, kind="derived",
                inputs=[metric], formula="(최근 월 값 ÷ 작년 같은 달 값 − 1) × 100", **common,
            ))
        return cards

    # -- new-month bookkeeping ------------------------------------------------------
    @staticmethod
    def _seen(ctx: RunContext, key: str, month: str) -> Tuple[bool, str]:
        """(is_new, first-seen date): new only on the report day a newer month first shows up.

        The very first sighting is not new: nothing changed, Merlin just started looking.
        """
        today = ctx.trade_date.isoformat()
        book = ctx.state.setdefault(SEEN_KEY, {})
        entry = book.get(key) or {}
        if not entry:
            book[key] = {"month": month, "first_seen": today, "baseline": True}
            return False, today
        if entry.get("month") != month:
            if entry.get("month", "") > month:
                return False, entry.get("first_seen", today)  # a stale answer must not look new
            entry = {"month": month, "first_seen": today}
            book[key] = entry
        return entry["first_seen"] == today and not entry.get("baseline"), entry["first_seen"]
