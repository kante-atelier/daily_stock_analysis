# -*- coding: utf-8 -*-
"""Re-review conditions written and checked by code, not by the AI (2026-12-12).

A verdict is looked at again when the stock moves unusually far from KOSPI. "Unusually" is measured on
the stock's own history, so a jumpy stock does not raise an alarm every day:

- one day: |stock day return - KOSPI day return| above the 95th percentile of that gap over the
  120 sessions up to the day the verdict was issued;
- 20 sessions: the same for the 20-session return gap, 90th percentile.

The thresholds come from the history up to the issue date only, so they do not move while the verdict
stands and anyone can recompute them later. Both series are on the KRX regular session. Meeting a
condition means "check the reasons again", never "sell".
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Optional

import pandas as pd

HISTORY_SESSIONS = 120
DAY_PERCENTILE, MONTH_PERCENTILE = 0.95, 0.90
MONTH = 20
MIN_SESSIONS = 60
RULE = (f"종목과 코스피의 수익률 차이가 이 종목의 최근 {HISTORY_SESSIONS}거래일 기록에서 하루는 상위 "
        f"{(1 - DAY_PERCENTILE) * 100:.0f}%, {MONTH}거래일은 상위 {(1 - MONTH_PERCENTILE) * 100:.0f}% 밖으로 벌어지면")


def _closes(frame: Any) -> Optional[pd.Series]:
    if frame is None or not len(frame) or "Close" not in getattr(frame, "columns", []):
        return None
    closes = frame["Close"].dropna().sort_index()
    closes.index = pd.DatetimeIndex([pd.Timestamp(day).normalize() for day in closes.index])
    return closes[~closes.index.duplicated(keep="last")]


def check(stock: Any, index: Any, issued_on: date, trade_date: date) -> Dict[str, Any]:
    """Thresholds fixed at ``issued_on`` and today's gaps against them. ``status`` is ok or missing."""
    result: Dict[str, Any] = {"status": "missing", "rule": RULE, "issued_on": issued_on.isoformat()}
    stock_closes, index_closes = _closes(stock), _closes(index)
    if stock_closes is None or index_closes is None:
        return result
    joined = pd.concat([stock_closes.rename("s"), index_closes.rename("i")], axis=1, join="inner")
    joined = joined[joined.index <= pd.Timestamp(trade_date)]
    if not len(joined) or joined.index[-1] != pd.Timestamp(trade_date):
        return result
    day_gap = (joined["s"].pct_change() - joined["i"].pct_change()) * 100
    month_gap = (joined["s"].pct_change(MONTH) - joined["i"].pct_change(MONTH)) * 100
    history = joined.index[joined.index <= pd.Timestamp(issued_on)][-HISTORY_SESSIONS:]
    day_history, month_history = day_gap.loc[history].dropna(), month_gap.loc[history].dropna()
    if len(day_history) < MIN_SESSIONS or len(month_history) < MIN_SESSIONS - MONTH:
        return result
    day_limit = round(float(day_history.abs().quantile(DAY_PERCENTILE)), 1)
    month_limit = round(float(month_history.abs().quantile(MONTH_PERCENTILE)), 1)
    today_day, today_month = float(day_gap.iloc[-1]), float(month_gap.iloc[-1])
    result.update(
        status="ok",
        sessions=len(day_history),
        day={"limit": day_limit, "today": round(today_day, 2), "met": abs(today_day) > day_limit},
        month={"limit": month_limit, "today": round(today_month, 2), "met": abs(today_month) > month_limit},
    )
    result["met"] = result["day"]["met"] or result["month"]["met"]
    return result


def lines(result: Dict[str, Any]) -> list:
    """Plain sentences for the page, every number from ``result``."""
    if result.get("status") != "ok":
        return []
    out = []
    for key, span in (("day", "하루"), ("month", f"{MONTH}거래일")):
        part = result[key]
        state = "충족 · 근거를 다시 확인" if part["met"] else "미충족"
        out.append(f"{span} 코스피 대비 차이가 ±{part['limit']:.1f}%p를 넘으면 → 오늘 {part['today']:+.2f}%p, {state}")
    return out
