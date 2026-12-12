# -*- coding: utf-8 -*-
"""Test every registered technique on past prices.

An event on day t is bought at the open of t+1 and valued at the close of session t+h
(t+1 is session 1), the same window the forecast ledger scores. Each event is compared
with every stock of the universe over the same window, so a rising market does not make
a technique look good. Events on the same date move together, so the test statistic is
computed over dates, not over events, and overlapping windows are discounted by the horizon.

The dates are split in two: the technique must work in the earlier part and again in the
later part it was not fitted on. Pairs of techniques are tried too, and because nobody
wrote a hypothesis for them first they must clear a higher bar.

Known limit: the universe is today's list, so stocks that left it are missing
(survivorship). Comparing against the same universe on the same dates removes most of
that from the excess, not all of it.
"""

from __future__ import annotations

import math
from itertools import combinations
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd

from . import conditions, costs

ADOPTED, REJECTED, INSUFFICIENT = "adopted", "rejected", "insufficient"
_SIGN = {"up": 1.0, "down": -1.0}


def forward_returns(rows: pd.DataFrame, horizons: Iterable[int]) -> pd.DataFrame:
    """Percent return from the next open to the close ``h`` sessions on, for every day."""
    entry = rows["Open"].shift(-1)
    return pd.DataFrame({f"fwd_{h}": (rows["Close"].shift(-h) / entry - 1.0) * 100.0 for h in horizons})


def build_panel(frames: Dict[str, pd.DataFrame], registry: Dict[str, Any]) -> pd.DataFrame:
    """Long table: one row per stock and day, technique flags and forward returns side by side."""
    parts: List[pd.DataFrame] = []
    for code, frame in frames.items():
        rows = conditions.clean(frame)
        if len(rows) < 2:
            continue
        part = pd.concat([conditions.flags(rows, registry), forward_returns(rows, registry["horizons"]),
                          conditions.measures(rows)], axis=1)
        part.insert(0, "code", code)
        part.index.name = "date"
        parts.append(part.reset_index())
    if not parts:
        return pd.DataFrame(columns=["date", "code"])
    return rank_flags(pd.concat(parts, ignore_index=True), registry)


def rank_flags(panel: pd.DataFrame, registry: Dict[str, Any]) -> pd.DataFrame:
    """Fill in the cross-sectional techniques: the top or bottom share of the universe on each selection day.

    Selection days are the last session of each month or week. A day with too few ranked
    stocks selects nothing.
    """
    rule = registry["rules"]["cross_section"]
    days = pd.Series(sorted(panel["date"].unique()))
    last_of = {
        "month": set(days.groupby([days.dt.year, days.dt.month]).max()),
        "week": set(days.groupby([days.dt.isocalendar().year, days.dt.isocalendar().week]).max()),
    }
    ranks: Dict[str, pd.Series] = {}
    for name, technique in registry["techniques"].items():
        if not technique.get("cross_section"):
            continue
        measure, side, when = (technique["params"][key] for key in ("measure", "side", "rebalance"))
        if measure not in ranks:
            grouped = panel.groupby("date")[measure]
            ranks[measure] = grouped.rank(pct=True).where(grouped.transform("count") >= rule["min_names"])
        picked = ranks[measure] > 1.0 - rule["share"] if side == "top" else ranks[measure] <= rule["share"]
        panel[name] = (picked & panel["date"].isin(last_of[when])).fillna(False).astype(bool)
    return panel


def _stats(panel: pd.DataFrame, flag: pd.Series, horizon: int) -> Dict[str, Any]:
    column = f"fwd_{horizon}"
    valid = panel[column].notna()
    base = panel.loc[valid, ["date", column]]
    events = panel.loc[valid & flag, ["date", column]]
    out: Dict[str, Any] = {"events": int(len(events)), "dates": 0, "up_rate": None, "mean_pct": None,
                           "base_up_rate": None, "base_mean_pct": None, "excess_pct": None, "t": None}
    if not len(base):
        return out
    out["base_up_rate"] = float((base[column] > 0).mean())
    out["base_mean_pct"] = float(base[column].mean())
    if not len(events):
        return out
    by_date = events.groupby("date")[column].mean()
    difference = by_date - base.groupby("date")[column].mean().reindex(by_date.index)
    out.update(dates=int(len(by_date)), up_rate=float((events[column] > 0).mean()),
               mean_pct=float(events[column].mean()), excess_pct=float(difference.mean()))
    independent = _independent(base["date"], difference.index, horizon)
    spread = float(difference.std(ddof=1)) if len(difference) > 1 else 0.0
    if independent >= 2 and spread > 0:
        out["t"] = float(difference.mean() / (spread / math.sqrt(independent)))
    return out


def _independent(all_dates: pd.Series, event_dates: pd.Index, horizon: int) -> float:
    """How many non-overlapping windows the event dates are worth.

    Two windows that start ``g`` sessions apart overlap unless ``g >= horizon``; each date adds
    ``min(1, g / horizon)``. Daily events count for about one in ``horizon``; monthly picks over a
    20-session horizon count in full.
    """
    sessions = pd.Index(sorted(all_dates.unique()))
    positions = sessions.get_indexer(event_dates)
    gaps = pd.Series(positions).sort_values().diff().dropna()
    return 1.0 + float((gaps / horizon).clip(upper=1.0).sum()) if len(positions) else 0.0


def _decide(expect: str, discovery: Dict[str, Any], validation: Dict[str, Any], min_t: float, rules: Dict[str, Any]) -> str:
    sign = _SIGN[expect]
    if validation["events"] < rules["adopt"]["min_events_validation"] or validation["t"] is None \
            or discovery["excess_pct"] is None:
        return INSUFFICIENT
    works = sign * discovery["excess_pct"] > 0 and sign * validation["excess_pct"] > 0 \
        and sign * validation["t"] >= min_t
    return ADOPTED if works else REJECTED


def _evaluate(panel: pd.DataFrame, flag: pd.Series, expect: str, horizon: int, split_date: pd.Timestamp,
              min_t: float, rules: Dict[str, Any]) -> Dict[str, Any]:
    early = panel["date"] <= split_date
    whole = _stats(panel, flag, horizon)
    discovery, validation = _stats(panel[early], flag[early], horizon), _stats(panel[~early], flag[~early], horizon)
    edge = None if whole["excess_pct"] is None else _SIGN[expect] * whole["excess_pct"]
    return {
        **whole, "discovery": discovery, "validation": validation,
        "status": _decide(expect, discovery, validation, min_t, rules),
        "edge_pct": edge,  # the excess, signed so that positive means the hypothesis held
        "edge_after_cost_pct": None if edge is None else edge - costs.round_trip_pct(rules),
        "worth_trading": costs.worth_trading(edge, rules),
    }


def run(frames: Dict[str, pd.DataFrame], registry: Dict[str, Any], watchlist: Iterable[str] = ()) -> Dict[str, Any]:
    """Results for every technique, every same-direction pair, and the watchlist's own history."""
    rules, horizons = registry["rules"], registry["horizons"]
    panel = build_panel(frames, registry)
    if not len(panel):
        return {"universe": 0, "techniques": {}, "pairs": {}, "stocks": {}}
    dates = sorted(panel["date"].unique())
    split_date = pd.Timestamp(dates[min(len(dates) - 1, int(len(dates) * rules["split"]["discovery_share"]))])
    names = list(registry["techniques"])
    result: Dict[str, Any] = {
        "universe": int(panel["code"].nunique()), "from": str(pd.Timestamp(dates[0]).date()),
        "to": str(pd.Timestamp(dates[-1]).date()), "split_date": str(split_date.date()),
        "round_trip_cost_pct": costs.round_trip_pct(rules), "action_threshold_pct": costs.action_threshold_pct(rules),
        "registry_version": registry["version"], "techniques": {}, "pairs": {}, "stocks": {},
    }
    for name in names:
        expect = registry["techniques"][name]["expect"]
        result["techniques"][name] = {
            "version": conditions.technique_version(name, registry), "expect": expect,
            "horizons": {str(h): _evaluate(panel, panel[name], expect, h, split_date,
                                           rules["adopt"]["min_t_registered"], rules) for h in horizons},
        }
    events_only = [name for name in names if not registry["techniques"][name].get("cross_section")]
    for first, second in combinations(events_only, 2):
        expect = registry["techniques"][first]["expect"]
        if expect != registry["techniques"][second]["expect"]:
            continue
        both = panel[first] & panel[second]
        if int(both.sum()) < rules["adopt"]["min_events_validation"]:
            continue
        result["pairs"][f"{first}+{second}"] = {
            "expect": expect,
            "horizons": {str(h): _evaluate(panel, both, expect, h, split_date,
                                           rules["adopt"]["min_t_generated"], rules) for h in horizons},
        }
    result["hypotheses_tested"] = (len(result["techniques"]) + len(result["pairs"])) * len(horizons)
    # With many hypotheses some pass by luck: t >= 2 in the hypothesis direction is about 2.3% of noise,
    # and the earlier period agreeing about half of that. A rough count of passes pure noise would give.
    result["expected_lucky_adoptions"] = round(len(result["techniques"]) * len(horizons) * 0.0114, 1)
    for code in watchlist:
        own = panel[panel["code"] == code]
        if not len(own):
            continue
        result["stocks"][code] = {
            name: {str(h): _own(own, name, h) for h in horizons} for name in names
        }
    return result


def _own(own: pd.DataFrame, name: str, horizon: int) -> Dict[str, Optional[float]]:
    values = own.loc[own[name] & own[f"fwd_{horizon}"].notna(), f"fwd_{horizon}"]
    return {"events": int(len(values)), "up_rate": float((values > 0).mean()) if len(values) else None,
            "mean_pct": float(values.mean()) if len(values) else None}
