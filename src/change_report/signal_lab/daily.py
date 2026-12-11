# -*- coding: utf-8 -*-
"""The daily side: which techniques fired today, what their record says, and which have gone stale.

``record`` writes one file per trade date with every firing across the universe. It is a
log of what the techniques said before the outcome was known, kept because adjusted
prices are rewritten later. ``live`` judges each adopted technique on its events since
registration and retires one whose recent run no longer beats the universe.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from . import backtest, conditions

RETIRED, LIVE, WAITING = "retired", "live", "waiting"


def firing(frames: Dict[str, pd.DataFrame], trade_date: date, registry: Dict[str, Any]) -> Dict[str, List[str]]:
    """{code: [technique, ...]} for stocks with at least one technique firing on ``trade_date``."""
    out: Dict[str, List[str]] = {}
    for code, frame in frames.items():
        rows = conditions.clean(frame)
        rows = rows[rows.index <= pd.Timestamp(trade_date)]
        if not len(rows) or rows.index[-1].date() != trade_date:
            continue  # no row for today: a halt or a late feed, never "nothing fired"
        today = conditions.flags(rows, registry).iloc[-1]
        names = [name for name in registry["techniques"] if bool(today[name])]
        if names:
            out[code] = names
    return out


def record(data_dir: Path, trade_date: date, signals: Dict[str, List[str]], frames: Dict[str, pd.DataFrame],
           registry: Dict[str, Any]) -> Optional[Path]:
    """Write today's firings once. A file already there is left as first written."""
    path = Path(data_dir) / "signal_lab" / "shadow" / f"{trade_date.isoformat()}.jsonl"
    if path.exists():
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for code, names in sorted(signals.items()):
        close = float(conditions.clean(frames[code])["Close"].loc[:pd.Timestamp(trade_date)].iloc[-1])
        for name in names:
            lines.append(json.dumps({
                "trade_date": trade_date.isoformat(), "code": code, "technique": name,
                "version": conditions.technique_version(name, registry),
                "expect": registry["techniques"][name]["expect"], "close": close,
            }, ensure_ascii=False))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return path


def live(frames: Dict[str, pd.DataFrame], registry: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Each technique's record on events since it was registered, most recent events only."""
    rules = registry["rules"]
    panel = backtest.build_panel(frames, registry)
    out: Dict[str, Dict[str, Any]] = {}
    if not len(panel):
        return out
    panel = panel[panel["date"] >= pd.Timestamp(registry["registered"])]
    for name, technique in registry["techniques"].items():
        out[name] = {}
        for horizon in registry["horizons"]:
            column = f"fwd_{horizon}"
            done = panel[panel[name] & panel[column].notna()].sort_values("date").tail(rules["retire"]["recent_events"])
            recent = panel[panel["date"].isin(done["date"])]
            stats = backtest._stats(recent, recent.index.isin(done.index), horizon)
            sign = 1.0 if technique["expect"] == "up" else -1.0
            if stats["events"] < rules["retire"]["recent_events"]:
                state = WAITING
            else:
                state = LIVE if sign * stats["excess_pct"] > 0 else RETIRED
            out[name][str(horizon)] = {**stats, "state": state}
    return out


def _percent(value: Optional[float]) -> str:
    return "자료 없음" if value is None else f"{value * 100:.0f}%"


def base_rate_lines(code: str, names: List[str], results: Dict[str, Any], registry: Dict[str, Any],
                    live_states: Optional[Dict[str, Dict[str, Any]]] = None) -> List[str]:
    """Plain lines for the AI opinion: what happened after each technique that fired today.

    Every horizon is listed with its sample size, the universe's ordinary rate next to it,
    and whether the technique passed the test, so the opinion can lean on what held up
    and discount what did not.
    """
    lines: List[str] = []
    verdict_words = {backtest.ADOPTED: "검증 통과", backtest.REJECTED: "검증 탈락", backtest.INSUFFICIENT: "표본 부족"}
    for name in names:
        technique, tested = registry["techniques"][name], results.get("techniques", {}).get(name)
        if not tested:
            continue
        expect = "오름" if technique["expect"] == "up" else "내림"
        for horizon, row in tested["horizons"].items():
            state = (live_states or {}).get(name, {}).get(horizon, {}).get("state")
            status = "최근 실전에서 안 통해 끔" if state == RETIRED else verdict_words[row["status"]]
            own = results.get("stocks", {}).get(code, {}).get(name, {}).get(horizon, {})
            own_text = f", 이 종목만 보면 {_percent(own.get('up_rate'))}({own['events']}건)" if own.get("events") else ""
            excess = "" if row["excess_pct"] is None else f", 같은 기간 시장 평균 대비 {row['excess_pct']:+.2f}%p"
            trade = " 비용을 빼도 남음." if row["worth_trading"] and row["status"] == backtest.ADOPTED else ""
            lines.append(
                f"{technique['name']}(가설: {expect}) 뒤 {horizon}거래일: 오른 비율 {_percent(row['up_rate'])}"
                f"({row['events']}건), 평소 {_percent(row['base_up_rate'])}{excess}{own_text}. [{status}]{trade}"
            )
    return lines


def note_line(code: str, names: List[str], direction: str, results: Dict[str, Any], registry: Dict[str, Any]) -> str:
    """One line for the note: the strongest tested technique that agrees with the opinion's direction."""
    best, best_edge = "", 0.0
    for name in names:
        technique = registry["techniques"][name]
        if technique["expect"] != direction:
            continue
        for horizon, row in results.get("techniques", {}).get(name, {}).get("horizons", {}).items():
            if row["status"] == backtest.ADOPTED and (row["edge_pct"] or 0.0) > best_edge:
                best_edge = row["edge_pct"]
                best = (f"이 조건의 과거 기록: {technique['name']} 뒤 {horizon}거래일에 오른 비율 "
                        f"{_percent(row['up_rate'])}({row['events']}건, 평소 {_percent(row['base_up_rate'])})")
    return best
