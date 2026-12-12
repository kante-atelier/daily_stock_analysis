# -*- coding: utf-8 -*-
"""Edges that come and go: when each technique worked, in which market state, and whether
following the recently working ones pays.

Ten years in one block averages a signal's good years with its dead ones. Three views here:

1. Timeline: the signed edge and t of every technique in each half-year.
2. Market states fixed in advance from what was known on the signal day (KOSPI above or below its
   200-day line, 20-day volatility above or below its trailing one-year median, before or after
   the AI era start). Each technique is tested inside each state with the usual earlier/later
   split and the stricter t >= 3 for generated hypotheses.
3. Follow the living: at the start of every half-year, using only the year before it, mark each
   technique alive (signed t >= 2 over the trailing year) or not; alive ones are split again by
   whether the last quarter still held (edge > 0) or already faded. The next half-year's edge of
   each group says whether recent life predicts more life, and whether a fading last quarter is an
   early death warning. This uses no hindsight: every choice is made with past data only.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from . import costs
from .backtest import _SIGN, _evaluate, _independent

AI_ERA_START = "2022-11-30"
ALIVE_T = 2.0
TRAIL_PERIODS = 2  # half-years in the trailing look-back (one year)


def daily_edge(panel: pd.DataFrame, flag: pd.Series, horizon: int) -> pd.DataFrame:
    """Per signal date: mean forward return of flagged rows minus the day's universe mean, and the count."""
    column = f"fwd_{horizon}"
    valid = panel[column].notna()
    base = panel.loc[valid].groupby("date")[column].mean()
    events = panel.loc[valid & flag].groupby("date")[column].agg(["mean", "count"])
    return pd.DataFrame({"edge": events["mean"] - base.reindex(events.index), "events": events["count"]})


def _window(edges: pd.DataFrame, sessions: pd.Index, horizon: int, sign: float) -> Dict[str, Any]:
    if not len(edges):
        return {"events": 0, "edge_pct": None, "t": None}
    signed = sign * edges["edge"]
    n = _independent(pd.Series(sessions), edges.index, horizon)
    spread = float(signed.std(ddof=1)) if len(signed) > 1 else 0.0
    t = float(signed.mean() / (spread / math.sqrt(n))) if n >= 2 and spread > 0 else None
    return {"events": int(edges["events"].sum()), "edge_pct": round(float(signed.mean()), 4), "t": t}


def _half_year(dates: pd.Index) -> pd.Series:
    return pd.Series([f"{d.year}H{1 if d.month <= 6 else 2}" for d in dates], index=dates)


def labels(index: pd.DataFrame) -> pd.DataFrame:
    """Market state per date, from KOSPI data up to and including that date."""
    close = index["Close"].astype(float)
    line = close.rolling(200, min_periods=200).mean()
    vol = close.pct_change().rolling(20, min_periods=20).std()
    typical = vol.rolling(250, min_periods=120).median()
    out = pd.DataFrame(index=close.index)
    out["uptrend"] = (close > line).where(line.notna())
    out["high_vol"] = (vol > typical).where(typical.notna())
    out["ai_era"] = close.index >= pd.Timestamp(AI_ERA_START)
    return out


STATES = {
    "uptrend": ("uptrend", True, "코스피 200일선 위"), "downtrend": ("uptrend", False, "코스피 200일선 아래"),
    "high_vol": ("high_vol", True, "변동성 높음(20일 변동성 > 1년 중앙값)"),
    "low_vol": ("high_vol", False, "변동성 낮음"),
    "ai_era": ("ai_era", True, "AI 시대(2022-11-30 이후)"), "pre_ai": ("ai_era", False, "AI 시대 이전"),
}


def run(panel: pd.DataFrame, registry: Dict[str, Any], index: Optional[pd.DataFrame]) -> Dict[str, Any]:
    rules, horizons = registry["rules"], registry["horizons"]
    names = list(registry["techniques"])
    sessions = pd.Index(sorted(panel["date"].unique()))
    dates = list(sessions)
    split_date = pd.Timestamp(dates[min(len(dates) - 1, int(len(dates) * rules["split"]["discovery_share"]))])
    period_of = _half_year(sessions)
    periods = list(dict.fromkeys(period_of.values))
    cost = costs.round_trip_pct(rules)
    out: Dict[str, Any] = {"periods": periods, "split_date": str(split_date.date()), "timeline": {}, "states": {},
                           "state_names": {key: value[2] for key, value in STATES.items()}, "follow": {}, "now": {}}

    # 1 and 3: timelines, and the follow-the-living test built from them
    cells: Dict[str, Dict[str, Any]] = {}
    for name in names:
        sign = _SIGN[registry["techniques"][name]["expect"]]
        out["timeline"][name] = {}
        for h in horizons:
            edges = daily_edge(panel, panel[name], h)
            by_period = {p: edges[period_of.reindex(edges.index).values == p] for p in periods}
            sessions_of = {p: sessions[period_of.values == p] for p in periods}
            row = {p: _window(by_period[p], sessions_of[p], h, sign) for p in periods}
            out["timeline"][name][str(h)] = row
            cells[f"{name}|{h}"] = {"sign": sign, "h": h, "edges": edges, "by_period": by_period,
                                    "sessions_of": sessions_of, "row": row}
    for h in horizons:
        groups: Dict[str, List[float]] = {"holding": [], "fading": [], "not_alive": []}
        pairs: List[tuple] = []
        for key, cell in cells.items():
            if cell["h"] != h:
                continue
            for k in range(TRAIL_PERIODS, len(periods)):
                trail_periods = periods[k - TRAIL_PERIODS:k]
                trail_edges = pd.concat([cell["by_period"][p] for p in trail_periods])
                trail_sessions = sessions[np.isin(period_of.values, trail_periods)]
                trail = _window(trail_edges, trail_sessions, h, cell["sign"])
                nxt = cell["row"][periods[k]]
                if nxt["edge_pct"] is None or trail["t"] is None:
                    continue
                prev = cell["row"][periods[k - 1]]["edge_pct"]
                if prev is not None:
                    pairs.append((prev, nxt["edge_pct"]))
                last_quarter_cut = trail_sessions[-min(len(trail_sessions), 63)] if len(trail_sessions) else None
                recent = trail_edges[trail_edges.index >= last_quarter_cut] if last_quarter_cut is not None else trail_edges
                recent_edge = float(cell["sign"] * recent["edge"].mean()) if len(recent) else None
                if trail["t"] >= ALIVE_T:
                    groups["holding" if recent_edge is not None and recent_edge > 0 else "fading"].append(nxt["edge_pct"])
                else:
                    groups["not_alive"].append(nxt["edge_pct"])
        summary = {}
        for group, values in groups.items():
            arr = np.array(values, dtype=float)
            spread = float(arr.std(ddof=1)) if len(arr) > 1 else 0.0
            summary[group] = {
                "cases": int(len(arr)), "next_edge_pct": round(float(arr.mean()), 4) if len(arr) else None,
                "share_positive": round(float((arr > 0).mean()), 3) if len(arr) else None,
                "t_across_cases": float(arr.mean() / (spread / math.sqrt(len(arr)))) if len(arr) > 1 and spread > 0 else None,
                "after_cost_pct": round(float(arr.mean()) - cost, 4) if len(arr) else None,
            }
        persistence = float(np.corrcoef(np.array(pairs).T)[0, 1]) if len(pairs) > 10 else None
        out["follow"][str(h)] = {"groups": summary, "half_year_persistence": persistence, "pairs": len(pairs)}

    # now: each technique's state at the end of the data, by the same rule
    last = periods[-TRAIL_PERIODS:]
    for key, cell in cells.items():
        name, h = key.split("|")
        trail_edges = cell["edges"][cell["edges"].index >= sessions[-min(len(sessions), 250)]]
        trail = _window(trail_edges, sessions[-250:], cell["h"], cell["sign"])
        recent = trail_edges[trail_edges.index >= sessions[-min(len(sessions), 63)]]
        recent_edge = float(cell["sign"] * recent["edge"].mean()) if len(recent) else None
        alive_periods = [p for p in periods if cell["row"][p]["t"] is not None and cell["row"][p]["t"] >= ALIVE_T]
        state = ("holding" if trail["t"] is not None and trail["t"] >= ALIVE_T and (recent_edge or 0) > 0 else
                 "fading" if trail["t"] is not None and trail["t"] >= ALIVE_T else
                 "dead" if trail["t"] is not None and trail["t"] <= 0 else "weak")
        out["now"].setdefault(name, {})[h] = {"trailing_year": trail, "last_quarter_edge_pct": recent_edge,
                                              "state": state, "alive_half_years": alive_periods, "of": len(periods)}
    out["now_window"] = {"periods": last}

    # 2: states fixed in advance
    if index is not None and len(index):
        state = labels(index).reindex(panel["date"].values)
        state.index = panel.index
        tested = 0
        for key, (column, value, _) in STATES.items():
            mask = (state[column] == value).fillna(False).astype(bool)
            out["states"][key] = {}
            for name in names:
                expect = registry["techniques"][name]["expect"]
                cut = panel[mask]
                out["states"][key][name] = {
                    str(h): _evaluate(cut, cut[name], expect, h, split_date, rules["adopt"]["min_t_generated"], rules)
                    for h in horizons}
                tested += len(horizons)
        out["state_hypotheses"] = tested
        out["state_expected_lucky"] = round(tested * 0.0007, 1)  # t >= 3 one way and the earlier half agreeing
    return out
