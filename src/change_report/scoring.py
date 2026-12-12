# -*- coding: utf-8 -*-
"""After-the-fact scoring windows.

One function measures the stock and the index the same way: from the open of
the first session after delivery to the close of the Nth session (that first
session is session 1). Both are price returns: the stock's adjusted price
against the KOSPI price index, never a total-return index.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, Iterable, Optional

import pandas as pd

# 1 = "total return" wording (never scored). 2 = price return vs KOSPI price index, the stock on the
# combined KRX + NXT day (its open/close did not match the index's session). 3 (2026-12-12) = both on
# the KRX regular session. Version 2 outcomes stay in the ledger as they were; they are not rescored.
SCORING_VERSION = 3
SCORING_EVENT = "stock price return > KOSPI price index return (KRX regular session)"
HORIZONS = (5, 20)


def window_return(frame: Optional[pd.DataFrame], start_session: date, horizon: int) -> Optional[float]:
    """Percent return from the open of ``start_session`` to the close ``horizon`` sessions in.

    None when the start session or any needed row is absent, or a price is empty.
    """
    if frame is None or len(frame) == 0 or "Open" not in frame.columns or "Close" not in frame.columns:
        return None
    rows = frame.sort_index()
    rows = rows[rows.index >= pd.Timestamp(start_session)]
    if len(rows) < horizon or rows.index[0].date() != start_session:
        return None
    start, end = rows["Open"].iloc[0], rows["Close"].iloc[horizon - 1]
    if pd.isna(start) or pd.isna(end) or start <= 0 or end <= 0:
        return None
    return (float(end) / float(start) - 1.0) * 100.0


def score_window(
    stock: Optional[pd.DataFrame],
    index: Optional[pd.DataFrame],
    start_session: date,
    horizon: int,
    ex_dividend_dates: Iterable[date] = (),
) -> Dict[str, Any]:
    """Did the stock beat the index over the window? Same start and end sessions for both."""
    stock_return = window_return(stock, start_session, horizon)
    index_return = window_return(index, start_session, horizon)
    result: Dict[str, Any] = {
        "scoring_version": SCORING_VERSION,
        "horizon_sessions": horizon,
        "start_session": start_session.isoformat(),
        "status": "missing",
    }
    if stock_return is None or index_return is None or stock is None or index is None:
        return result
    stock_rows = stock.sort_index()[stock.sort_index().index >= pd.Timestamp(start_session)].index[:horizon]
    index_rows = index.sort_index()[index.sort_index().index >= pd.Timestamp(start_session)].index[:horizon]
    if list(stock_rows) != list(index_rows):
        return result  # a halted day on one side: the windows no longer line up
    end_session = stock_rows[-1].date()
    result.update(
        status="scored",
        end_session=end_session.isoformat(),
        stock_return_pct=stock_return,
        index_return_pct=index_return,
        excess_pct_point=stock_return - index_return,
        beat_index=stock_return > index_return,
        # A price return drops on the ex-dividend date while the comparison stays price-only: flag it.
        ex_dividend_in_window=any(start_session <= day <= end_session for day in ex_dividend_dates),
    )
    return result
