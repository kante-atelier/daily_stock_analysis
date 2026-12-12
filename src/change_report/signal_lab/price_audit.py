# -*- coding: utf-8 -*-
"""Check a price table before anything is computed from it.

A test on dirty prices finds patterns in the dirt. These checks name the rows that cannot
be right (an unadjusted split looks like a 50% fall in one day) and the rows where two
sources disagree, so one standard can be fixed and kept.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

DAILY_LIMIT_PCT = 30.0  # KRX daily price limit since 2015-06-15
OLD_DAILY_LIMIT_PCT = 15.0
LIMIT_CHANGED = pd.Timestamp("2015-06-15")
_SLACK_PCT = 1.0  # tick rounding at the limit


def audit(frame: pd.DataFrame, calendar: Optional[pd.DatetimeIndex] = None) -> Dict[str, Any]:
    """Counts and the first few dates of each kind of fault in one stock's daily table."""
    rows = frame.sort_index()
    faults: Dict[str, List[str]] = {}

    def note(kind: str, index: pd.Index) -> None:
        if len(index):
            faults[kind] = [str(pd.Timestamp(day).date()) for day in index]

    note("duplicate_date", rows.index[rows.index.duplicated()])
    rows = rows[~rows.index.duplicated(keep="last")]
    prices = rows[[column for column in ("Open", "High", "Low", "Close") if column in rows.columns]].astype(float)
    note("empty_or_non_positive", rows.index[(prices.isna() | (prices <= 0)).any(axis=1)])
    if {"High", "Low", "Close"} <= set(prices.columns):
        good = prices[(prices > 0).all(axis=1)]
        note("high_below_low", good.index[good["High"] < good["Low"]])
        note("close_outside_range", good.index[(good["Close"] > good["High"]) | (good["Close"] < good["Low"])])
    if "Close" in prices.columns:
        change = prices["Close"].where(prices["Close"] > 0).pct_change().abs() * 100.0
        limit = pd.Series(DAILY_LIMIT_PCT, index=change.index).where(change.index >= LIMIT_CHANGED, OLD_DAILY_LIMIT_PCT)
        # A move past the exchange's daily limit is a split or dividend the series was not adjusted for, or a bad row.
        note("move_beyond_daily_limit", change.index[change > limit + _SLACK_PCT])
    if calendar is not None and len(rows):
        expected = calendar[(calendar >= rows.index[0]) & (calendar <= rows.index[-1])]
        note("missing_session", expected.difference(rows.index))
    return {"rows": int(len(rows)), "faults": {kind: {"count": len(days), "first": days[:5]} for kind, days in faults.items()}}


def compare(first: pd.DataFrame, second: pd.DataFrame, column: str = "Close", tolerance_pct: float = 0.01) -> Dict[str, Any]:
    """Days on which two sources give a different value for the same column."""
    joined = pd.concat([first[column].astype(float), second[column].astype(float)], axis=1, keys=["first", "second"]).dropna()
    gap = ((joined["first"] / joined["second"] - 1.0).abs() * 100.0) if len(joined) else pd.Series(dtype=float)
    differing = gap[gap > tolerance_pct]
    return {
        "days_compared": int(len(joined)), "days_differing": int(len(differing)),
        "largest_gap_pct": float(differing.max()) if len(differing) else 0.0,
        "examples": [{"date": str(day.date()), "first": float(joined.loc[day, "first"]),
                      "second": float(joined.loc[day, "second"])} for day in differing.index[-5:]],
    }
