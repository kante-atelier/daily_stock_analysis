# -*- coding: utf-8 -*-
"""KR prices and KOSPI index: FinanceDataReader first, yfinance as a stand-in for the index only.

Measured on the Mac (2026-12-09): FinanceDataReader's stock rows (Naver daily chart) are the
KRX + NXT combined day: the close is the last trade up to NXT's 20:00 close and the volume is
the sum of both venues. yfinance ``.KS`` rows have the KRX regular-session close but the combined
volume, and leave the latest close empty for hours. Their meanings differ, so yfinance never
stands in for stock prices; the KOSPI index is computed by KRX alone, so it may.

A frame whose last row is not the report's trade date is reported as NOT_PUBLISHED, never as a
zero or as "no change".
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Callable, List, Optional

import pandas as pd

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic, market_key
from .base import ALLOWED, UNCLEAR, Provider, RunContext, UsageRights

logger = logging.getLogger(__name__)

OhlcvReader = Callable[[str, str, str], pd.DataFrame]
MIN_VOLUME_HISTORY = 20
MOMENTUM_SESSIONS = 20
KOSPI = ("KS11", "코스피")
HISTORY_DAYS = 200  # calendar days: enough sessions for the 60-session shadow-rule window
COMBINED_CLOSE_TIME = "20:00"  # NXT after-market close: the combined day's last trade


def _fdr_reader(symbol: str, start: str, end: str) -> pd.DataFrame:
    import FinanceDataReader as fdr

    return fdr.DataReader(symbol, start, end)


def _yf_reader(symbol: str, start: str, end: str) -> pd.DataFrame:
    import yfinance as yf

    ticker = "^KS11" if symbol == KOSPI[0] else f"{symbol}.KS"
    end_exclusive = (pd.Timestamp(end) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    frame = yf.Ticker(ticker).history(start=start, end=end_exclusive, auto_adjust=False)
    if frame is not None and len(frame) and getattr(frame.index, "tz", None) is not None:
        frame.index = frame.index.tz_localize(None)
    return frame


class _PriceProvider(Provider):
    equivalence_group = "kr_price_krw_adjusted_regular_session"
    origin = ""
    index_origin = ""

    def __init__(self, reader: Optional[OhlcvReader] = None):
        self._reader = reader or self._default_reader()

    def _default_reader(self) -> OhlcvReader:
        raise NotImplementedError

    @property
    def reader(self) -> OhlcvReader:
        """The raw table reader, for after-the-fact scoring of stocks outside the watchlist."""
        return self._reader

    def supports(self, topic: Topic) -> bool:
        return topic in (Topic.PRICE, Topic.INDEX)

    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        if topic == Topic.INDEX:
            symbol, name, owner, unit = KOSPI[0], KOSPI[1], market_key(ctx.market), "PT"
        elif topic == Topic.PRICE and security is not None:
            symbol, name, owner, unit = security.code, security.name, security.key, "KRW"
        else:
            return self._result(topic, DataStatus.UNSUPPORTED)

        start = (ctx.trade_date - timedelta(days=HISTORY_DAYS)).isoformat()
        end = ctx.trade_date.isoformat()
        try:
            frame = self._reader(symbol, start, end)
        except Exception as exc:  # network / upstream layout change
            logger.warning("Price fetch failed for %s via %s: %s", topic.value, self.name, type(exc).__name__)
            return self._result(topic, DataStatus.FETCH_FAILED, detail=type(exc).__name__)
        result = self._build(topic, frame, name, owner, unit, ctx)
        if result.status == DataStatus.OK:
            # Raw rows for code-only calculations (shadow rules). Keys starting with "_" are never saved.
            ctx.state.setdefault("_frames", {})[owner] = frame
        return result

    def _build(self, topic, frame, name, owner, unit, ctx: RunContext) -> FetchResult:
        if frame is None or len(frame) == 0 or "Close" not in frame.columns:
            # An empty table is a failed lookup, not "volume 0".
            return self._result(topic, DataStatus.FETCH_FAILED, detail="empty frame")
        frame = frame[frame["Close"].notna()].sort_index()
        frame = frame[frame.index <= pd.Timestamp(ctx.trade_date)]
        if len(frame) < 2:
            return self._result(topic, DataStatus.FETCH_FAILED, detail="not enough rows")
        last_day = frame.index[-1].date()
        if last_day != ctx.trade_date:
            return self._result(
                topic, DataStatus.NOT_PUBLISHED, detail=f"latest row {last_day}, expected {ctx.trade_date}"
            )

        as_of = ctx.trade_date.isoformat()
        prev_day = frame.index[-2].date().isoformat()
        is_index = topic == Topic.INDEX
        close_time = "15:30" if is_index else COMBINED_CLOSE_TIME
        close_label = "정규장 종가" if is_index else "종가(KRX+NXT 통합)"
        close = float(frame["Close"].iloc[-1])
        prev_close = float(frame["Close"].iloc[-2])
        common = dict(
            security=owner,
            topic=topic.value,
            source=self.name,
            origin=self.index_origin if topic == Topic.INDEX else self.origin,
            collected_at=ctx.collected_at,
            published_at=f"{as_of} {close_time} KST",
            published_precision="session_close",
            note="수정주가 기준" if topic == Topic.PRICE else "",
        )
        cards: List[EvidenceCard] = [
            EvidenceCard(metric="close", label=f"{name} {close_label}", value=close, unit=unit, as_of=as_of, **common),
            EvidenceCard(
                metric="prev_close",
                label=f"{name} 직전 거래일 종가",
                value=prev_close,
                unit=unit,
                as_of=prev_day,
                is_new=False,
                **{**common, "published_at": f"{prev_day} {close_time} KST"},
            ),
        ]
        if prev_close > 0:
            cards.append(
                EvidenceCard(
                    metric="change_pct",
                    label=f"{name} 전일 대비 등락률",
                    value=(close / prev_close - 1.0) * 100.0,
                    unit="PCT",
                    signed=True,
                    as_of=as_of,
                    kind="derived",
                    formula="(종가 ÷ 직전 거래일 종가 − 1) × 100",
                    inputs=["close", "prev_close"],
                    **common,
                )
            )
        if len(frame) > MOMENTUM_SESSIONS:
            base = float(frame["Close"].iloc[-1 - MOMENTUM_SESSIONS])
            if base > 0:
                cards.append(
                    EvidenceCard(
                        metric="return_20d",
                        label=f"{name} 최근 20거래일 수익률",
                        value=(close / base - 1.0) * 100.0,
                        unit="PCT",
                        signed=True,
                        as_of=as_of,
                        period=f"{frame.index[-1 - MOMENTUM_SESSIONS].date()}~{as_of}",
                        kind="derived",
                        formula="(종가 ÷ 20거래일 전 종가 − 1) × 100",
                        inputs=["close"],
                        is_new=False,
                        **common,
                    )
                )
        if topic == Topic.PRICE and "Volume" in frame.columns:
            volume = float(frame["Volume"].iloc[-1])
            history = frame["Volume"].iloc[-1 - MIN_VOLUME_HISTORY:-1]
            cards.append(
                EvidenceCard(
                    metric="volume", label=f"{name} 거래량(KRX+NXT 합산)", value=volume, unit="SHARES", as_of=as_of, **common
                )
            )
            median = float(history.median()) if len(history) == MIN_VOLUME_HISTORY else 0.0
            if median > 0:
                cards.append(
                    EvidenceCard(
                        metric="volume_ratio",
                        label=f"{name} 거래량(최근 20거래일 중앙값 대비)",
                        value=volume / median,
                        unit="RATIO",
                        as_of=as_of,
                        kind="derived",
                        formula="거래량 ÷ 직전 20거래일 거래량 중앙값",
                        inputs=["volume"],
                        **common,
                    )
                )
        return self._result(topic, DataStatus.OK, cards)


class FdrPriceProvider(_PriceProvider):
    name = "FinanceDataReader"
    origin = "네이버 금융 일별 시세(KRX+NXT 통합)"
    index_origin = "KRX 지수(FDR 캐시 저장소)"
    rights = UsageRights(
        redistribute=UNCLEAR, ai_input=ALLOWED, basis="공개 시세의 개인 조회용. 제3자 배포는 하지 않음"
    )

    def _default_reader(self) -> OhlcvReader:
        return _fdr_reader


class YfinancePriceProvider(_PriceProvider):
    name = "yfinance"
    origin = "Yahoo Finance"
    index_origin = "Yahoo Finance"
    rights = UsageRights(redistribute=UNCLEAR, basis="비공식 라이브러리. 개인 조회용")

    def supports(self, topic: Topic) -> bool:
        # Stock rows mean something else here (regular-session close, combined volume): index only.
        return topic == Topic.INDEX

    def _default_reader(self) -> OhlcvReader:
        return _yf_reader
