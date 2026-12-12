# -*- coding: utf-8 -*-
"""Does last night's US chip and AI move tell us anything we can still trade in Korea?

The US session of date d closes before the Korean session of date d+1 opens, so most of a big
US move is already in the Korean open. What a buyer at the open can still earn is what comes
after it. For each Korean session t this measures, against the latest US session dated before t:

- gap: last close to today's open (already gone when the market opens),
- open-to-close today, and open today to the close h sessions in (what a buyer at the open gets),
- the same measures for the KOSPI index, so a stock's move can be told apart from the market's.

Big US days are those beyond the trailing 250-session 80th (or 20th) percentile, so no day is
judged with a threshold computed from later days. The test is the same as for techniques: the
event days must beat the ordinary day in the earlier 70% and again in the later 30%.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, Optional

import pandas as pd

from . import conditions, costs

US_SYMBOLS = {"^SOX": "필라델피아 반도체지수", "NVDA": "엔비디아", "MU": "마이크론", "AMD": "AMD", "TSM": "TSMC"}
WINDOW, QUANTILE, MIN_HISTORY = 250, 0.8, 120
# The AI era starts with ChatGPT's release (2022-11-30): the day AI demand became a mass-market story.
# Nvidia's data-centre guidance (2023-05-24) is the later candidate; the earlier date keeps the era
# long enough to test while still excluding the 2022 chip downturn that preceded it.
AI_ERA_START = "2022-11-30"


def us_overnight(us: pd.DataFrame, korean_days: pd.DatetimeIndex) -> pd.Series:
    """For each Korean session, the close-to-close return of the latest US session dated before it."""
    close = us["Close"].astype(float).sort_index()
    change = close.pct_change() * 100.0
    position = close.index.searchsorted(korean_days, side="left") - 1  # strictly before the Korean date
    values = [change.iloc[p] if p >= 1 else float("nan") for p in position]
    return pd.Series(values, index=korean_days)


def korean_moves(stock: pd.DataFrame, index: Optional[pd.DataFrame], horizons: Iterable[int]) -> pd.DataFrame:
    rows = conditions.clean(stock)  # suspended days carry Open=0; such rows are dropped, never filled
    out = pd.DataFrame(index=rows.index)
    out["gap"] = (rows["Open"] / rows["Close"].shift(1) - 1.0) * 100.0
    for h in horizons:
        out[f"open_{h}"] = (rows["Close"].shift(-(h - 1)) / rows["Open"] - 1.0) * 100.0
    if index is not None and len(index):
        market = index.sort_index().reindex(rows.index)
        out["market_gap"] = (market["Open"] / market["Close"].shift(1) - 1.0) * 100.0
        for h in horizons:
            out[f"excess_{h}"] = out[f"open_{h}"] - (market["Close"].shift(-(h - 1)) / market["Open"] - 1.0) * 100.0
    return out


def _compare(event: pd.Series, everyday: pd.Series, horizon: int) -> Dict[str, Any]:
    event, everyday = event.dropna(), everyday.dropna()
    out: Dict[str, Any] = {"events": int(len(event)), "mean_pct": None, "ordinary_pct": None, "difference_pct": None,
                           "up_rate": None, "t": None}
    if len(everyday):
        out["ordinary_pct"] = float(everyday.mean())
    if len(event) < 2 or not len(everyday):
        return out
    difference = event.mean() - everyday.mean()
    independent = max(2.0, len(event) / horizon) if horizon > 1 else float(len(event))
    spread = float(event.std(ddof=1))
    out.update(mean_pct=float(event.mean()), difference_pct=float(difference), up_rate=float((event > 0).mean()),
               t=float(difference / (spread / math.sqrt(independent))) if spread > 0 else None)
    return out


def correlation(us_move: pd.Series, moves: pd.DataFrame, column: str) -> Optional[float]:
    joined = pd.concat([us_move, moves[column]], axis=1).dropna()
    return float(joined.corr().iloc[0, 1]) if len(joined) > 30 else None


def study(stock: pd.DataFrame, index: Optional[pd.DataFrame], us: pd.DataFrame, horizons=(1, 5, 20),
          rules: Optional[Dict[str, Any]] = None, era_start: str = AI_ERA_START) -> Dict[str, Any]:
    """One Korean stock against one US series: how much is in the open, and what follows big US days."""
    moves = korean_moves(stock, index, horizons)
    us_move = us_overnight(us, moves.index)
    high = us_move.rolling(WINDOW, min_periods=MIN_HISTORY).quantile(QUANTILE).shift(1)
    low = us_move.rolling(WINDOW, min_periods=MIN_HISTORY).quantile(1.0 - QUANTILE).shift(1)
    days = moves.index[us_move.notna()]
    split = days[min(len(days) - 1, int(len(days) * 0.7))] if len(days) else None
    result: Dict[str, Any] = {
        "from": str(days[0].date()) if len(days) else None, "to": str(days[-1].date()) if len(days) else None,
        "split_date": str(split.date()) if split is not None else None,
        "correlation": {}, "events": {},
    }
    era = moves.index >= pd.Timestamp(era_start)
    for column in ("gap", "open_1") + (("excess_1",) if "excess_1" in moves else ()):
        result["correlation"][column] = {
            "all": correlation(us_move, moves, column),
            "before": correlation(us_move[~era], moves[~era], column),
            "since": correlation(us_move[era], moves[era], column),
            "era_start": era_start,
        }
    cost = costs.round_trip_pct(rules) if rules else None
    for name, flag, expect in (("us_up_big", us_move > high, "up"), ("us_down_big", us_move < low, "down")):
        flag = flag.fillna(False)
        result["events"][name] = {"expect": expect, "horizons": {}}
        for h in horizons:
            column = f"excess_{h}" if f"excess_{h}" in moves else f"open_{h}"
            early = moves.index <= split if split is not None else moves.index == moves.index
            whole = _compare(moves.loc[flag, column], moves[column], h)
            discovery = _compare(moves.loc[flag & early, column], moves.loc[early, column], h)
            validation = _compare(moves.loc[flag & ~early, column], moves.loc[~early, column], h)
            sign = 1.0 if expect == "up" else -1.0
            held = all(part["difference_pct"] is not None and sign * part["difference_pct"] > 0
                       for part in (discovery, validation))
            strong = validation["t"] is not None and sign * validation["t"] >= 2.0 and validation["events"] >= 30
            edge = None if whole["difference_pct"] is None else sign * whole["difference_pct"]
            in_era = _compare(moves.loc[flag & era, column], moves.loc[era, column], h)
            in_era["status"] = ("insufficient" if in_era["events"] < 30 else
                                "strong" if in_era["t"] is not None and sign * in_era["t"] >= 2.0 else "weak")
            result["events"][name]["horizons"][str(h)] = {
                **whole, "measure": column, "discovery": discovery, "validation": validation,
                "status": "adopted" if held and strong else ("insufficient" if validation["events"] < 30 else "rejected"),
                "edge_pct": edge, "edge_after_cost_pct": None if edge is None or cost is None else edge - cost,
                "gap_mean_pct": float(moves.loc[flag, "gap"].mean()) if flag.any() else None,
                "ai_era": in_era,
            }
    return result


CHIP_CODES = ("005930", "000660")  # the stocks the rule was tested on (kante adopted it 2026-12-12)


def chip_overnight_rule(lab: Any, code: str, today: Optional[pd.Timestamp] = None) -> Optional[str]:
    """The adopted holding rule for Samsung and SK hynix, with tonight's thresholds, as one fact line.

    The note goes out before the US session that decides tomorrow's Korean open, so the rule is
    conditional: the thresholds are the trailing 250-session 80th and 20th percentiles of the
    Philadelphia chip index, the same cut the test used. None when the stock is not a chip stock or
    the saved US table is missing or stale.
    """
    from pathlib import Path

    if code not in CHIP_CODES:
        return None
    path = Path(lab) / "us" / "SOX.csv"
    if not path.exists():
        return None
    close = pd.read_csv(path, index_col=0, parse_dates=True)["Close"].astype(float).sort_index()
    change = close.pct_change().dropna() * 100.0
    if len(change) < MIN_HISTORY:
        return None
    today = pd.Timestamp(today) if today is not None else pd.Timestamp.today().normalize()
    if (today - change.index[-1]).days > 10:
        return None
    window = change.iloc[-WINDOW:]
    up, down = float(window.quantile(QUANTILE)), float(window.quantile(1.0 - QUANTILE))
    return (f"미국 반도체 밤사이 규칙(10년 검증, 선장 채택): 오늘 밤 필라델피아 반도체지수가 {up:+.1f}% 이상 오르면 "
            f"내일 이 종목은 시가가 1~2% 뜨지만 시가 이후로는 시장보다 약했습니다. 그날은 시가 추격 매수 금지, "
            f"보유분 일부는 시가에 정리. {down:+.1f}% 이하로 내리면 반대로 시가가 바닥인 경우가 많아 시가 투매 금지.")
