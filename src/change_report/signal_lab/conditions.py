# -*- coding: utf-8 -*-
"""Technique conditions as whole-history flags, one boolean column per technique.

A flag on day t uses rows up to and including t only. "First day" conditions fire on the
day the state begins, so a run of days in the same state is one event, not many.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict

import pandas as pd

REGISTRY_PATH = Path(__file__).with_name("techniques.json")
COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def load_registry(path: Path = REGISTRY_PATH) -> Dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def clean(frame: pd.DataFrame) -> pd.DataFrame:
    """Sorted rows with positive prices only. A bad row is dropped, never filled in."""
    rows = frame[[column for column in COLUMNS if column in frame.columns]].sort_index()
    rows = rows[~rows.index.duplicated(keep="last")].astype(float)
    prices = rows[[column for column in ("Open", "High", "Low", "Close") if column in rows.columns]]
    return rows[(prices > 0).all(axis=1) & prices.notna().all(axis=1)]


def rsi(close: pd.Series, period: int) -> pd.Series:
    """Wilder's RSI. The first ``period`` values are empty."""
    change = close.diff()
    gain = change.clip(lower=0.0).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    loss = (-change.clip(upper=0.0)).ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    value = 100.0 - 100.0 / (1.0 + gain / loss)
    return value.where(loss > 0, 100.0).where(gain.notna() & loss.notna())


def _first_day(state: pd.Series) -> pd.Series:
    """True on the day ``state`` turns on; the day before must be known and off."""
    before = state.shift(1)
    return (state == True) & (before == False)  # noqa: E712 - NaN must compare false on both sides


def _known(state: pd.Series, *inputs: pd.Series) -> pd.Series:
    """``state`` as an object series that is NaN wherever an input is missing."""
    known = pd.Series(True, index=state.index)
    for series in inputs:
        known &= series.notna()
    return state.astype(object).where(known)


def _rsi_le(rows, p):
    value = rsi(rows["Close"], p["period"])
    return _first_day(_known(value <= p["level"], value))


def _rsi_ge(rows, p):
    value = rsi(rows["Close"], p["period"])
    return _first_day(_known(value >= p["level"], value))


def _bands(rows, p):
    middle = rows["Close"].rolling(p["period"]).mean()
    spread = rows["Close"].rolling(p["period"]).std(ddof=0) * p["width"]
    return middle - spread, middle + spread


def _bb_lower(rows, p):
    lower, _ = _bands(rows, p)
    return _first_day(_known(rows["Close"] < lower, lower))


def _bb_upper(rows, p):
    _, upper = _bands(rows, p)
    return _first_day(_known(rows["Close"] > upper, upper))


def _ma_up(rows, p):
    average = rows["Close"].rolling(p["period"]).mean()
    return _first_day(_known(rows["Close"] > average, average))


def _ma_down(rows, p):
    average = rows["Close"].rolling(p["period"]).mean()
    return _first_day(_known(rows["Close"] < average, average))


def _high_breakout(rows, p):
    prior_high = rows["High"].rolling(p["lookback"]).max().shift(1)
    return _first_day(_known(rows["Close"] > prior_high, prior_high))


def _drop_day(rows, p):
    change = rows["Close"].pct_change() * 100.0
    return (change <= -p["drop_pct"]).fillna(False)


def _volume_spike_up(rows, p):
    if "Volume" not in rows.columns:
        return pd.Series(False, index=rows.index)
    usual = rows["Volume"].rolling(p["lookback"]).mean().shift(1)
    return ((rows["Volume"] >= usual * p["multiple"]) & (usual > 0) & (rows["Close"] > rows["Close"].shift(1))).fillna(False)


def adx(rows: pd.DataFrame, period: int) -> pd.Series:
    """Wilder's ADX from daily high, low and close."""
    up, down = rows["High"].diff(), -rows["Low"].diff()
    plus = up.where((up > down) & (up > 0), 0.0)
    minus = down.where((down > up) & (down > 0), 0.0)
    before = rows["Close"].shift(1)
    true_range = pd.concat([rows["High"] - rows["Low"], (rows["High"] - before).abs(), (rows["Low"] - before).abs()],
                           axis=1).max(axis=1).where(before.notna())
    smooth = dict(alpha=1.0 / period, adjust=False, min_periods=period)
    ranged = true_range.ewm(**smooth).mean()
    plus_di = 100.0 * plus.where(before.notna()).ewm(**smooth).mean() / ranged
    minus_di = 100.0 * minus.where(before.notna()).ewm(**smooth).mean() / ranged
    total = plus_di + minus_di
    spread = (100.0 * (plus_di - minus_di).abs() / total).where(total > 0, 0.0).where(total.notna())
    return spread.ewm(**smooth).mean()


def _usual_volume(rows: pd.DataFrame, sessions: int = 5) -> pd.Series:
    """Average volume of the sessions before today. Empty where there is no volume column."""
    if "Volume" not in rows.columns:
        return pd.Series(float("nan"), index=rows.index)
    return rows["Volume"].rolling(sessions).mean().shift(1)


def _volume_at_least(rows: pd.DataFrame, multiple: float) -> pd.Series:
    usual = _usual_volume(rows)
    return (rows["Volume"] >= usual * multiple) & (usual > 0) if "Volume" in rows.columns else usual.notna()


def _aligned(rows: pd.DataFrame, strict: bool = False) -> pd.Series:
    ma5, ma10, ma20 = (rows["Close"].rolling(n).mean() for n in (5, 10, 20))
    state = (ma5 > ma10) & (ma10 > ma20) if strict else (ma5 >= ma10) & (ma10 >= ma20)
    return _known(state, ma20)


def _rsi_adx(rows, p):
    value, trend = rsi(rows["Close"], p["rsi_period"]), adx(rows, p["adx_period"])
    return _first_day(_known((value < p["rsi_below"]) & (trend < p["adx_below"]), value, trend))


def _squeeze_breakout(rows, p):
    lower, upper = _bands(rows, p)
    middle = rows["Close"].rolling(p["period"]).mean()
    width = (upper - lower) / middle
    tight = width.shift(1) <= width.shift(1).rolling(p["lookback"]).quantile(p["quantile"])
    percent_b = (rows["Close"] - lower) / (upper - lower)
    state = tight & (percent_b >= p["percent_b"]) & _volume_at_least(rows, p["volume_multiple"])
    return _first_day(_known(state, width.shift(1).rolling(p["lookback"]).max(), _usual_volume(rows)))


def _bottom_volume(rows, p):
    high, low = rows["High"].rolling(p["lookback"]).max().shift(1), rows["Low"].rolling(p["lookback"]).min().shift(1)
    fallen = (low / high - 1.0) * 100.0 <= -p["decline_pct"]
    return (fallen & _volume_at_least(rows, p["volume_multiple"]) & (rows["Close"] > rows["Open"])).fillna(False)


def _box_position(rows, p):
    high, low = rows["High"].rolling(p["lookback"]).max().shift(1), rows["Low"].rolling(p["lookback"]).min().shift(1)
    width = (high / low - 1.0) * 100.0
    box = (width >= p["min_width_pct"]) & (width <= p["max_width_pct"])
    return box, (rows["Close"] - low) / (high - low), high


def _box_bottom(rows, p):
    box, position, known = _box_position(rows, p)
    return _first_day(_known(box & (position <= p["zone"]), known))


def _box_top(rows, p):
    box, position, known = _box_position(rows, p)
    return _first_day(_known(box & (position >= 1.0 - p["zone"]), known))


def _bull_alignment(rows, p):
    ma20 = rows["Close"].rolling(20).mean()
    rising = ma20 > ma20.shift(p["slope_sessions"])
    return _first_day(_known((_aligned(rows) == True) & rising, ma20.shift(p["slope_sessions"])))  # noqa: E712


def _golden_cross(rows, p):
    fast, slow = rows["Close"].rolling(p["fast"]).mean(), rows["Close"].rolling(p["slow"]).mean()
    crossed = _first_day(_known(fast > slow, slow))
    near = (rows["Close"] / slow - 1.0).abs() * 100.0 <= p["max_gap_pct"]
    return (crossed & near & _volume_at_least(rows, p["volume_multiple"])).fillna(False)


def _momentum_quality(rows, p):
    close = rows["Close"]
    drawdown = (close / close.rolling(60).max() - 1.0).rolling(60).min() * 100.0
    volatility = close.pct_change().rolling(20).std() * (252 ** 0.5) * 100.0
    state = (close > close.shift(20)) & (close > close.shift(60)) & (drawdown >= -p["max_drawdown_pct"]) \
        & (volatility <= p["max_volatility_pct"])
    return _first_day(_known(state, close.shift(60), drawdown))


def _one_yang_three_yin(rows, p):
    first_open, first_close = rows["Open"].shift(4), rows["Close"].shift(4)
    state = (first_close > first_open * (1.0 + p["body_pct"] / 100.0)) & (rows["Close"] > rows["Open"]) \
        & (rows["Close"] > first_close)
    for back in (1, 2, 3):
        state &= (rows["Low"].shift(back) >= first_open) & (rows["Close"].shift(back) <= first_close) \
            & (rows["Close"].shift(back) >= first_open)
    return state.fillna(False)


def _shrink_pullback(rows, p):
    ma5, ma10 = rows["Close"].rolling(5).mean(), rows["Close"].rolling(10).mean()
    usual = _usual_volume(rows)
    quiet = (rows["Volume"] < usual * p["volume_multiple"]) if "Volume" in rows.columns else usual.notna()
    state = (_aligned(rows, strict=True) == True) & (rows["Close"] <= ma5 * 1.01) & (rows["Close"] >= ma10 * 0.98) & quiet  # noqa: E712
    return _first_day(_known(state, rows["Close"].rolling(20).mean(), usual))


def _volume_breakout(rows, p):
    prior_high = rows["High"].rolling(p["lookback"]).max().shift(1)
    spread = rows["High"] - rows["Low"]
    strong_close = (rows["Close"] >= rows["High"] - spread * p["close_zone"]) | (spread <= 0)
    near = (rows["Close"] / rows["Close"].rolling(5).mean() - 1.0) * 100.0 < p["max_gap_pct"]
    return ((rows["Close"] > prior_high) & _volume_at_least(rows, p["volume_multiple"]) & strong_close & near).fillna(False)


def _vcp_breakout(rows, p):
    close = rows["Close"]
    ma20, ma60 = close.rolling(20).mean(), close.rolling(60).mean()
    swing = (rows["High"] - rows["Low"]) / close
    contraction = swing.rolling(10).mean().shift(1) / swing.rolling(20).mean().shift(11)
    trend = (close > ma20) & (close > ma60) & (ma20 > ma20.shift(5)) & (close > close.shift(60)) \
        & ((close / rows["High"].rolling(60).max() - 1.0) * 100.0 >= -p["near_high_pct"])
    breakout = (close > rows["High"].rolling(20).max().shift(1)) & _volume_at_least(rows, p["volume_multiple"])
    return (trend & (contraction < p["contraction"]) & breakout).fillna(False)


_FUNCTIONS: Dict[str, Callable[[pd.DataFrame, Dict[str, Any]], pd.Series]] = {
    "rsi14_le30": _rsi_le, "rsi14_ge70": _rsi_ge, "bb_lower_break": _bb_lower, "bb_upper_break": _bb_upper,
    "ma20_cross_up": _ma_up, "ma20_cross_down": _ma_down, "ma60_cross_up": _ma_up, "ma60_cross_down": _ma_down,
    "high20_breakout": _high_breakout, "drop5_day": _drop_day, "volume_spike_up": _volume_spike_up,
    "rsi6_adx_reversal": _rsi_adx, "bb_squeeze_breakout": _squeeze_breakout, "bottom_volume": _bottom_volume,
    "box_bottom": _box_bottom, "box_top": _box_top, "bull_alignment": _bull_alignment,
    "ma5_10_golden_cross": _golden_cross, "ma10_20_golden_cross": _golden_cross, "momentum_quality": _momentum_quality,
    "one_yang_three_yin": _one_yang_three_yin, "shrink_pullback": _shrink_pullback, "volume_breakout": _volume_breakout,
    "vcp_breakout": _vcp_breakout,
}


def flags(frame: pd.DataFrame, registry: Dict[str, Any]) -> pd.DataFrame:
    """One boolean column per registered technique, indexed like the cleaned frame."""
    rows = clean(frame)
    out = pd.DataFrame(index=rows.index)
    for name, technique in registry["techniques"].items():
        if technique.get("cross_section"):
            out[name] = False  # needs the whole universe on that date: see backtest.rank_flags
        else:
            out[name] = _FUNCTIONS[name](rows, technique["params"]).astype(bool) if len(rows) else False
    return out


def measures(frame: pd.DataFrame) -> pd.DataFrame:
    """Per-stock numbers that cross-sectional techniques rank across the universe. Day t uses rows up to t."""
    rows = clean(frame)
    close, change = rows["Close"], rows["Close"].pct_change()
    return pd.DataFrame({
        "mom_12_1": close.shift(21) / close.shift(252) - 1.0,  # the last month is left out on purpose
        "ret_21": close / close.shift(21) - 1.0,
        "ret_5": close / close.shift(5) - 1.0,
        "vol_60": change.rolling(60).std(),
        "high_252": close / rows["High"].rolling(252).max(),
        "max_21": change.rolling(21).max(),
    }, index=rows.index)


MEASURES = ("mom_12_1", "ret_21", "ret_5", "vol_60", "high_252", "max_21")


def technique_version(name: str, registry: Dict[str, Any]) -> str:
    technique = registry["techniques"][name]
    params = ",".join(f"{key}={value}" for key, value in sorted(technique["params"].items()))
    return f"{name}/v{technique['version']}:{params}"
