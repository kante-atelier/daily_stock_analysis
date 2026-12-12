# -*- coding: utf-8 -*-
"""Where is the AI era on the path the internet era took?

Each era is a dated start (internet: Netscape's listing, 1995-08-09; AI: ChatGPT's release,
2022-11-30). For every long price series (Nasdaq, the Philadelphia chip index, KOSPI, Samsung)
this measures, from each start:

- the internet era's whole arc: gain to the peak, sessions to the peak, the fall after it and how
  long that took, and how many 10% and 20% pullbacks came on the way up;
- the AI era so far: gain, sessions elapsed, worst fall, the same pullback counts;
- two readings of "where are we": the internet era at the same number of sessions in, and the
  session at which the internet era first reached the AI era's present gain;
- late-boom gauges at the internet peak and today: one-year gain and distance above the 200-day line.

Only prices are used. This is an analogy between two booms, not a tested signal: there is one
internet era, so nothing here has a sample size.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pandas as pd

ERAS = {
    "internet": {"name": "인터넷 시대", "start": "1995-08-09", "why": "넷스케이프 상장(대중 인터넷 투자 붐의 출발점)"},
    "ai": {"name": "AI 시대", "start": "2022-11-30", "why": "ChatGPT 출시(AI 수요가 대중적 이야기가 된 날)"},
}
INTERNET_END = "2003-12-31"  # the internet arc is read up to the bottom after the bust


def _pullbacks(close: pd.Series, depth: float) -> int:
    """Separate falls of at least depth (0.1 = 10%) from a running high, counted once until a new high."""
    count, peak, inside = 0, None, False
    for value in close:
        if peak is None or value >= peak:
            peak, inside = value, False
        elif not inside and value <= peak * (1.0 - depth):
            count, inside = count + 1, True
    return count


def _gauges(close: pd.Series, at: pd.Timestamp) -> Dict[str, Optional[float]]:
    upto = close.loc[:at]
    year = upto.iloc[-1] / upto.iloc[-253] - 1.0 if len(upto) > 252 else None
    line = upto.rolling(200).mean().iloc[-1] if len(upto) >= 200 else None
    return {"one_year_gain_pct": None if year is None else round(year * 100.0, 1),
            "above_200d_pct": None if line is None or pd.isna(line) else round((upto.iloc[-1] / line - 1.0) * 100.0, 1)}


def _worst_fall(close: pd.Series) -> float:
    return float((close / close.cummax() - 1.0).min() * 100.0)


def internet_arc(close: pd.Series) -> Optional[Dict[str, Any]]:
    start = pd.Timestamp(ERAS["internet"]["start"])
    path = close.loc[start:INTERNET_END].dropna()
    if len(path) < 500 or path.index[0] - start > pd.Timedelta(days=10):
        return None  # the series does not cover the internet era
    peak_at = path.idxmax()
    after = path.loc[peak_at:]
    trough_at = after.idxmin()
    rise = path.loc[:peak_at]
    return {
        "start": str(path.index[0].date()), "peak": str(peak_at.date()), "trough": str(trough_at.date()),
        "gain_to_peak_pct": round((path.loc[peak_at] / path.iloc[0] - 1.0) * 100.0, 1),
        "sessions_to_peak": int(len(rise) - 1),
        "fall_after_peak_pct": round((path.loc[trough_at] / path.loc[peak_at] - 1.0) * 100.0, 1),
        "sessions_peak_to_trough": int(len(after.loc[:trough_at]) - 1),
        "pullbacks_10_on_the_way_up": _pullbacks(rise, 0.10), "pullbacks_20_on_the_way_up": _pullbacks(rise, 0.20),
        "worst_fall_on_the_way_up_pct": round(_worst_fall(rise), 1),
        "at_peak": _gauges(close, peak_at),
    }


def ai_so_far(close: pd.Series) -> Optional[Dict[str, Any]]:
    path = close.loc[pd.Timestamp(ERAS["ai"]["start"]):].dropna()
    if len(path) < 20:
        return None
    return {
        "start": str(path.index[0].date()), "last": str(path.index[-1].date()),
        "gain_pct": round((path.iloc[-1] / path.iloc[0] - 1.0) * 100.0, 1), "sessions": int(len(path) - 1),
        "high_so_far": str(path.idxmax().date()),
        "below_high_pct": round((path.iloc[-1] / path.max() - 1.0) * 100.0, 1),
        "pullbacks_10": _pullbacks(path, 0.10), "pullbacks_20": _pullbacks(path, 0.20),
        "worst_fall_pct": round(_worst_fall(path), 1), "now": _gauges(close, path.index[-1]),
    }


def analog(close: pd.Series, arc: Dict[str, Any], now: Dict[str, Any]) -> Dict[str, Any]:
    """Two placements of today on the internet path: by time elapsed and by gain reached."""
    path = close.loc[pd.Timestamp(arc["start"]):INTERNET_END].dropna()
    rise = path.loc[:arc["peak"]]
    gain = path / path.iloc[0] - 1.0
    same_time = min(now["sessions"], len(path) - 1)
    out: Dict[str, Any] = {
        "by_time": {"date": str(path.index[same_time].date()), "gain_then_pct": round(gain.iloc[same_time] * 100.0, 1),
                    "sessions_left_to_peak": arc["sessions_to_peak"] - same_time,
                    "share_of_rise_elapsed": round(same_time / max(1, arc["sessions_to_peak"]), 2)},
    }
    reached = gain.loc[:arc["peak"]] >= now["gain_pct"] / 100.0
    if reached.any():
        first = int(reached.values.argmax())
        out["by_gain"] = {"date": str(rise.index[first].date()), "sessions_in": first,
                          "sessions_left_to_peak": arc["sessions_to_peak"] - first,
                          "gain_still_to_come_pct": round((rise.iloc[-1] / rise.iloc[first] - 1.0) * 100.0, 1)}
    else:
        out["by_gain"] = {"date": None, "note": "AI 시대 상승이 인터넷 시대 고점 상승폭을 이미 넘음"}
    return out


def compare(series: Dict[str, pd.Series]) -> Dict[str, Any]:
    """series: name -> daily close. Returns the per-series arcs and placements."""
    out: Dict[str, Any] = {"eras": ERAS, "series": {}}
    for name, close in series.items():
        close = close.dropna().sort_index()
        arc, now = internet_arc(close), ai_so_far(close)
        body: Dict[str, Any] = {"internet": arc, "ai": now,
                                "data_from": str(close.index[0].date()) if len(close) else None}
        if arc and now:
            body["analog"] = analog(close, arc, now)
        out["series"][name] = body
    return out
