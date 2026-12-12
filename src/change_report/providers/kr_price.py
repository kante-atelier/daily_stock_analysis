# -*- coding: utf-8 -*-
"""KR prices and KOSPI index: FinanceDataReader first, yfinance as a stand-in for the index only.

Measured on the Mac (2026-12-09): FinanceDataReader's stock rows (Naver daily chart) are the
KRX + NXT combined day: the close is the last trade up to NXT's 20:00 close and the volume is
the sum of both venues. yfinance ``.KS`` rows have the KRX regular-session close but the combined
volume, and leave the latest close empty for hours. Their meanings differ, so yfinance never
stands in for stock prices; the KOSPI index is computed by KRX alone, so it may.

A frame whose last row is not the report's trade date is reported as NOT_PUBLISHED, never as a
zero or as "no change".

Stock prices are compared with the KOSPI index, which closes at 15:30 on KRX. Since 2026-12-12 the
primary stock source is therefore the KRX regular session (``RegularSessionPriceProvider``): yfinance
rows for the history, and for the last few sessions the 15:30 closing-auction bar of Naver's minute
chart (measured 2026-12-12: it is KRX-only and kept for about six sessions; yfinance had no close for
12-11 even at 04:00 the next day). Volume stays the combined KRX + NXT figure.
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


NAVER_MINUTE_URL = "https://api.stock.naver.com/chart/domestic/item/{code}/minute"
REGULAR_CLOSE = "153000"  # KRX closing auction
RECENT_SESSIONS = 6  # Naver keeps minute bars for about this many sessions
CLOSE_TOLERANCE = 0.001  # yfinance vs the 15:30 bar: larger gaps are logged and the bar wins


def _naver_minute_bars(symbol: str, day: str) -> list:
    """KRX minute bars 09:00-15:30 for ``day`` (YYYY-MM-DD). Empty list when none are served."""
    import requests

    stamp = day.replace("-", "")
    response = requests.get(
        NAVER_MINUTE_URL.format(code=symbol),
        params={"startDateTime": f"{stamp}0900", "endDateTime": f"{stamp}1530"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=10,
    )
    response.raise_for_status()
    rows = response.json()
    return [row for row in rows if str(row.get("localDateTime", "")).startswith(stamp)]


def regular_session_frame(
    symbol: str,
    start: str,
    end: str,
    history: Optional[OhlcvReader] = None,
    combined: Optional[OhlcvReader] = None,
    minute: Optional[Callable[[str, str], list]] = None,
) -> pd.DataFrame:
    """Daily KRX regular-session OHLC for a stock, with the combined (KRX + NXT) volume.

    History comes from yfinance; each of the last ``RECENT_SESSIONS`` sessions of the combined table is
    checked against the 15:30 closing-auction bar, which fills a close yfinance has not published yet.
    A session with neither stays empty, so the caller reports it as not published.
    """
    history = history or _yf_reader
    combined = combined or _fdr_reader
    minute = minute or _naver_minute_bars
    try:
        frame = history(symbol, start, end)
    except Exception as exc:  # the recent sessions below can still be filled
        logger.warning("Regular-session history failed for %s: %s", symbol, type(exc).__name__)
        frame = None
    columns = ["Open", "High", "Low", "Close", "Volume"]
    frame = pd.DataFrame(columns=columns, dtype=float) if frame is None or not len(frame) else frame.copy()
    for column in columns:
        if column not in frame.columns:
            frame[column] = float("nan")
    frame = frame[columns].astype(float)
    frame.index = pd.DatetimeIndex([pd.Timestamp(day).normalize() for day in frame.index])
    both = combined(symbol, start, end)
    if both is None or not len(both):
        return frame.sort_index()
    both = both.copy()
    both.index = pd.DatetimeIndex([pd.Timestamp(day).normalize() for day in both.index])
    for day in both.index[-RECENT_SESSIONS:]:
        stamp = day.date().isoformat()
        try:
            bars = minute(symbol, stamp)
        except Exception as exc:
            logger.warning("Minute bars failed for %s %s: %s", symbol, stamp, type(exc).__name__)
            bars = []
        closing = [bar for bar in bars if str(bar.get("localDateTime", ""))[8:] <= REGULAR_CLOSE]
        if not closing:
            continue
        close = float(closing[-1]["currentPrice"])
        if day in frame.index:
            known = frame.at[day, "Close"]
            if pd.notna(known) and abs(known / close - 1.0) > CLOSE_TOLERANCE:
                logger.warning("Regular close differs for %s %s: yfinance %s, 15:30 bar %s", symbol, stamp, known, close)
            frame.at[day, "Close"] = close
            if pd.isna(frame.at[day, "Open"]):
                frame.at[day, "Open"] = float(closing[0]["openPrice"])
        else:
            frame.loc[day] = [
                float(closing[0]["openPrice"]),
                max(float(bar["highPrice"]) for bar in closing),
                min(float(bar["lowPrice"]) for bar in closing),
                close,
                float("nan"),
            ]
        if "Volume" in both.columns and pd.notna(both.at[day, "Volume"]):
            frame.at[day, "Volume"] = float(both.at[day, "Volume"])
    return frame.sort_index()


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
    stock_close_time = COMBINED_CLOSE_TIME
    stock_close_label = "종가(KRX+NXT 통합)"
    stock_note = "수정주가 기준"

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
        close_time = "15:30" if is_index else self.stock_close_time
        close_label = "정규장 종가" if is_index else self.stock_close_label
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
            note=self.stock_note if topic == Topic.PRICE else "",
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

    def supports(self, topic: Topic) -> bool:
        # Its stock rows are the combined KRX + NXT day; stocks come from RegularSessionPriceProvider.
        return topic == Topic.INDEX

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


class RegularSessionPriceProvider(_PriceProvider):
    """Stocks on the KRX regular session, the same session as the KOSPI index."""

    name = "KRX 정규장 시세"
    equivalence_group = "kr_price_regular_session"
    origin = "KRX 정규장 종가(yfinance 일별 + 네이버 15:30 분봉), 거래량은 KRX+NXT 합산"
    rights = UsageRights(redistribute=UNCLEAR, ai_input=ALLOWED, basis="공개 시세의 개인 조회용. 제3자 배포는 하지 않음")
    stock_close_time = "15:30"
    stock_close_label = "정규장 종가(KRX)"
    stock_note = "수정 전 주가"

    def supports(self, topic: Topic) -> bool:
        return topic == Topic.PRICE

    def _default_reader(self) -> OhlcvReader:
        return regular_session_frame


def regular_reader(symbol: str, start: str, end: str) -> pd.DataFrame:
    """Daily rows on the KRX regular session: the KOSPI index from FDR, stocks from ``regular_session_frame``."""
    if symbol == KOSPI[0]:
        return _fdr_reader(symbol, start, end)
    return regular_session_frame(symbol, start, end)
