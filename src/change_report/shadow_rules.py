# -*- coding: utf-8 -*-
"""Shadow rules: price-only signals recorded for later comparison.

They are computed here from raw rows, never by an AI, and never shown to one:
the results go to the verdict log only (not to any prompt, not to the change
triage, not to Telegram). Their verdict weight is zero.

Rules and thresholds live in ``shadow_policy.json`` and are fixed before the
record starts. Changing a threshold means a new ``version`` and one more
``attempt`` in that file, so tuning shows up in the log.

A rule answers ``fired``, ``not_fired`` or ``missing``. Any empty or non-positive
open/high/low/close inside the window makes the answer ``missing``: gaps are
never filled in.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

FIRED, NOT_FIRED, MISSING = "fired", "not_fired", "missing"
_POLICY_PATH = Path(__file__).with_name("shadow_policy.json")
_COLUMNS = ("Open", "High", "Low", "Close")


def load_policy(path: Path = _POLICY_PATH) -> Dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def rule_version(name: str, policy: Dict[str, Any]) -> str:
    rule = policy["rules"][name]
    params = ",".join(
        f"{key}={value}" for key, value in sorted(rule.items()) if key not in ("version", "attempt")
    )
    return (
        f"{name}/v{rule['version']}/attempt{rule['attempt']}:{params},"
        f"window={policy['window_sessions']},start={policy['start_date']}"
    )


def _window(frame: Optional[pd.DataFrame], trade_date: date, sessions: int) -> Optional[pd.DataFrame]:
    """The last ``sessions`` rows ending on the trade date, or None when anything is missing."""
    if frame is None or len(frame) == 0 or any(column not in frame.columns for column in _COLUMNS):
        return None
    rows = frame[frame.index <= pd.Timestamp(trade_date)].sort_index().tail(sessions)
    if len(rows) < sessions or rows.index[-1].date() != trade_date:
        return None
    values = rows[list(_COLUMNS)]
    if values.isna().any().any() or (values <= 0).any().any():
        return None
    return values.astype(float)


def _wilder(values: List[float], period: int) -> List[Optional[float]]:
    """Wilder smoothing seeded with a simple average of the first ``period`` values."""
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < period:
        return out
    average = sum(values[:period]) / period
    out[period - 1] = average
    for index in range(period, len(values)):
        average = (average * (period - 1) + values[index]) / period
        out[index] = average
    return out


def rsi(closes: List[float], period: int) -> List[Optional[float]]:
    changes = [closes[index] - closes[index - 1] for index in range(1, len(closes))]
    gains = _wilder([max(change, 0.0) for change in changes], period)
    losses = _wilder([max(-change, 0.0) for change in changes], period)
    out: List[Optional[float]] = [None]
    for gain, loss in zip(gains, losses):
        if gain is None or loss is None:
            out.append(None)
        elif loss == 0:
            out.append(100.0 if gain > 0 else 50.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + gain / loss))
    return out


def adx(highs: List[float], lows: List[float], closes: List[float], period: int) -> List[Optional[float]]:
    true_range, plus_dm, minus_dm = [], [], []
    for index in range(1, len(closes)):
        up, down = highs[index] - highs[index - 1], lows[index - 1] - lows[index]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        true_range.append(
            max(highs[index] - lows[index], abs(highs[index] - closes[index - 1]), abs(lows[index] - closes[index - 1]))
        )
    smooth_tr, smooth_plus, smooth_minus = (_wilder(series, period) for series in (true_range, plus_dm, minus_dm))
    dx: List[float] = []
    for tr, plus, minus in zip(smooth_tr, smooth_plus, smooth_minus):
        if tr is None or plus is None or minus is None:
            continue
        plus_di, minus_di = (100.0 * plus / tr, 100.0 * minus / tr) if tr > 0 else (0.0, 0.0)
        total = plus_di + minus_di
        dx.append(100.0 * abs(plus_di - minus_di) / total if total > 0 else 0.0)
    smoothed = _wilder(dx, period)
    # Align to the close series: one row lost to differences, period-1 to the first smoothing.
    return [None] * (len(closes) - len(smoothed)) + smoothed


def _first_day(today: Optional[bool], yesterday: Optional[bool]) -> str:
    if today is None or yesterday is None:
        return MISSING
    return FIRED if today and not yesterday else NOT_FIRED


def rsi_reversal(window: pd.DataFrame, rule: Dict[str, Any]) -> Dict[str, Any]:
    closes = window["Close"].tolist()
    rsi_series = rsi(closes, rule["rsi_period"])
    adx_series = adx(window["High"].tolist(), window["Low"].tolist(), closes, rule["adx_period"])

    def inside(index: int) -> Optional[bool]:
        if rsi_series[index] is None or adx_series[index] is None:
            return None
        return rsi_series[index] < rule["rsi_below"] and adx_series[index] < rule["adx_below"]

    return {
        "state": _first_day(inside(-1), inside(-2)),
        "values": {"rsi": rsi_series[-1], "adx": adx_series[-1]},
    }


def donchian_breakout(window: pd.DataFrame, rule: Dict[str, Any]) -> Dict[str, Any]:
    lookback = rule["lookback"]
    closes, highs = window["Close"].tolist(), window["High"].tolist()

    def above(index: int) -> Optional[bool]:
        position = len(closes) + index
        if position - lookback < 0:
            return None
        # The channel is the highest high of the prior sessions, today excluded.
        return closes[position] > max(highs[position - lookback:position])

    # A run of consecutive new highs is one event: only its first day fires.
    return {
        "state": _first_day(above(-1), above(-2)),
        "values": {"close": closes[-1], "prior_high": max(highs[-1 - lookback:-1])},
    }


_RULES = {"rsi_reversal_5d": rsi_reversal, "donchian_breakout_20d": donchian_breakout}
RULE_NAMES = tuple(_RULES)


def evaluate(
    frame: Optional[pd.DataFrame], trade_date: date, policy: Optional[Dict[str, Any]] = None
) -> Dict[str, Dict[str, Any]]:
    """State of every shadow rule for one stock on one trade date."""
    policy = policy or load_policy()
    window = _window(frame, trade_date, policy["window_sessions"])
    results: Dict[str, Dict[str, Any]] = {}
    for name, function in _RULES.items():
        rule = policy["rules"][name]
        outcome = function(window, rule) if window is not None else {"state": MISSING, "values": {}}
        results[name] = {
            **outcome,
            "rule_version": rule_version(name, policy),
            "primary_horizon": rule["primary_horizon"],
            "secondary_horizon": rule["secondary_horizon"],  # stored too; the primary horizon never changes
        }
    return results


def virtual_policies(
    sent_verdict: Dict[str, Any], rules: Dict[str, Dict[str, Any]], policy: Optional[Dict[str, Any]] = None
) -> Dict[str, Dict[str, Any]]:
    """``actual_merlin`` plus one hypothetical policy per rule (that rule added, nothing else).

    On a day the rule did not fire the hypothetical policy is an exact copy of
    the real verdict. When it fired and the real outlook for the rule's primary
    horizon is the neutral bucket, the hypothetical outlook moves one fixed step.
    """
    from .analysis import state_from_outlook

    policy = policy or load_policy()
    virtual = policy["virtual_policy"]
    actual = {key: sent_verdict.get(key) for key in ("verdict", "outlook_5d", "outlook_20d")}
    policies: Dict[str, Dict[str, Any]] = {"actual_merlin": dict(actual)}
    for name, result in rules.items():
        copy = dict(actual)
        field = f"outlook_{result['primary_horizon']}d"
        if result["state"] == FIRED and actual.get(field) == virtual["from_outlook"]:
            copy[field] = virtual["to_outlook"]
            if field == "outlook_20d":
                copy["verdict"] = state_from_outlook(copy[field])
        copy["policy_diverged"] = copy != actual
        copy["policy_version"] = virtual["version"]
        policies[f"merlin_plus_{name}"] = copy
    return policies
