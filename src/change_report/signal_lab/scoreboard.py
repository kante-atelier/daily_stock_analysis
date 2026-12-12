# -*- coding: utf-8 -*-
"""One yardstick for every voice in the ledger, and what each confidence grade is worth.

The verdict program, the AI opinion, broadcast picks and the shadow rules are all signals.
Each is scored the same way here: over the same 5- and 20-session windows, on the stock's
own return, as if the signal had been followed (an "up" call earns the return, a "down"
call earns its negative). Only first samples count; a repeated or carried call is skipped.

Confidence grades are checked against what happened: a grade means something only if
"높음" is right more often than "낮음". The share of money a grade deserves follows from
its record (half Kelly); until a grade has enough calls a fixed 3:2:1 ratio stands in.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

HORIZONS = (5, 20)
_UP, _DOWN = ("높음", "매우 높음"), ("낮음", "매우 낮음")
_SHADOW_DIRECTION = {"rsi_reversal_5d": "up", "donchian_breakout_20d": "up"}


def _verdict_direction(predicted: Dict[str, Any], horizon: int) -> str:
    bucket = predicted.get(f"outlook_{horizon}d")
    return "up" if bucket in _UP else ("down" if bucket in _DOWN else "")


def _summary(followed: List[float], cost_pct: float) -> Dict[str, Any]:
    if not followed:
        return {"n": 0, "hit_rate": None, "mean_followed_pct": None, "mean_after_cost_pct": None}
    mean = sum(followed) / len(followed)
    return {"n": len(followed), "hit_rate": sum(1 for value in followed if value > 0) / len(followed),
            "mean_followed_pct": mean, "mean_after_cost_pct": mean - cost_pct}


def sources(records: Iterable[Dict[str, Any]], cost_pct: float) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """{source: {horizon: summary}} over every scored first sample in the ledger."""
    records = list(records)
    shadows: Dict[Tuple[str, str], List[str]] = {}
    for record in records:
        if record.get("type") == "verdict":
            fired = [name for name, rule in (record.get("shadow_rules") or {}).items()
                     if rule.get("state") == "fired" and name in _SHADOW_DIRECTION]
            shadows[(record.get("security", ""), record.get("trade_date", ""))] = fired
    followed: Dict[str, Dict[int, List[float]]] = {}

    def add(source: str, horizon: int, direction: str, stock_return: float) -> None:
        if direction in ("up", "down"):
            value = stock_return if direction == "up" else -stock_return
            followed.setdefault(source, {h: [] for h in HORIZONS})[horizon].append(value)

    for record in records:
        horizon = record.get("horizon_sessions")
        if record.get("type") != "outcome" or record.get("status") != "scored" or horizon not in HORIZONS:
            continue
        kind, predicted, stock_return = record.get("forecast_type"), record.get("predicted") or {}, record["stock_return_pct"]
        if kind == "verdict":
            # Shadow rules ride on the verdict's window whether or not the verdict was a new sample.
            for name in shadows.get((record.get("security", ""), record.get("forecast_date", "")), []):
                add(f"shadow:{name}", horizon, _SHADOW_DIRECTION[name], stock_return)
        if not record.get("new_sample"):
            continue
        if kind == "verdict":
            add("verdict", horizon, _verdict_direction(predicted, horizon), stock_return)
        elif kind == "ai_call":
            add("ai_call", horizon, predicted.get("direction") or "", stock_return)
        elif kind == "broadcast_pick":
            add("broadcast_pick", horizon, "up", stock_return)
    return {source: {str(h): _summary(values[h], cost_pct) for h in HORIZONS} for source, values in sorted(followed.items())}


def calibration(records: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """AI opinion calls by confidence grade, each judged on the horizon the call itself named."""
    grades: Dict[str, List[float]] = {}
    for record in records:
        result = record.get("call_result") or {}
        if record.get("type") != "outcome" or record.get("status") != "scored" or not result.get("own_horizon"):
            continue
        grade, earned = (record.get("predicted") or {}).get("confidence"), result.get("advice_return_pct")
        if grade and earned is not None:
            grades.setdefault(grade, []).append(float(earned))
    out: Dict[str, Dict[str, Any]] = {}
    for grade, earned in grades.items():
        wins, losses = [value for value in earned if value > 0], [-value for value in earned if value <= 0]
        out[grade] = {
            "n": len(earned), "hit_rate": len(wins) / len(earned),
            "mean_win_pct": sum(wins) / len(wins) if wins else None,
            "mean_loss_pct": sum(losses) / len(losses) if losses else None,
        }
    return out


def kelly_share(hit_rate: float, mean_win: Optional[float], mean_loss: Optional[float]) -> float:
    """Kelly's share of capital for one bet: p - (1 - p) / b, where b is win size over loss size."""
    if not mean_win or mean_win <= 0:
        return 0.0
    if not mean_loss or mean_loss <= 0:
        return 1.0
    return max(0.0, hit_rate - (1.0 - hit_rate) / (mean_win / mean_loss))


def weights(grades: Dict[str, Dict[str, Any]], rules: Dict[str, Any]) -> Dict[str, Any]:
    """Share of capital per confidence grade. Measured when every grade has enough calls, else the fixed ratio."""
    sizing = rules["sizing"]
    ratio = sizing["default_ratio"]
    if any(grades.get(grade, {}).get("n", 0) < sizing["min_calls"] for grade in ratio):
        return {"basis": "default_ratio", "ratio": dict(ratio),
                "calls": {grade: grades.get(grade, {}).get("n", 0) for grade in ratio}, "min_calls": sizing["min_calls"]}
    shares = {
        grade: min(sizing["cap"], sizing["kelly_fraction"] * kelly_share(
            grades[grade]["hit_rate"], grades[grade]["mean_win_pct"], grades[grade]["mean_loss_pct"]))
        for grade in ratio
    }
    ordered = shares["높음"] >= shares["보통"] >= shares["낮음"]
    return {"basis": "half_kelly", "share_of_capital": shares, "grades_in_order": ordered}
