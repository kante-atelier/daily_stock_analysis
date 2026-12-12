# -*- coding: utf-8 -*-
"""Forecast ledger: one id per forecast, outcomes as their own records, and the prices behind them.

Three things are added to the hash-chained log (``Store``); nothing already written is changed:

* ``forecast_id`` on every verdict, and one ``broadcast_pick`` record per pick heard on a programme;
* ``price_snapshot``: the day's price tables saved as files, with their sha256 in the log;
* ``outcome``: the result of a 5 or 20 session window, written once, when the window is complete;
* ``ai_call``: one line per forecast made in the AI opinion (direction, timing, size, what would
  break it), locked before any result exists and scored on what a buyer would have earned.

Everything here runs after the decision lock and is never fed back into a verdict.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pandas as pd

from .models import market_key
from .scoring import HORIZONS, SCORING_EVENT, SCORING_VERSION, score_window
from .store import Store

logger = logging.getLogger(__name__)

LEDGER_SCHEMA = 1
# How a pick was said decides whether it is a forecast at all. "관심" is a mention and is never scored.
CLAIM_TYPES = {"단정": "forecast", "조건부": "conditional", "관심": "mention"}
SCORED_CLAIMS = ("forecast", "conditional")
# The same speaker repeating the same stock within this many days is one recommendation, not a new sample.
EPISODE_DAYS = 30
PICK_HISTORY_DAYS = 10  # calendar days read before a pick's window, so the start session is on file

# AI opinion calls. The opinion writer hands these over as fields next to its prose; nothing is
# parsed back out of the prose afterwards.
DIRECTIONS = ("up", "down", "flat")
ACTIONS = ("buy", "sell", "hold", "wait")
REASON_TAGS = ("chart_bollinger", "chart_rsi", "chart_ma", "chart_pattern", "industry", "flow", "event", "broadcast")
CONFIDENCES = ("높음", "보통", "낮음")
CALL_HORIZONS = (1, 5, 20)  # scored for every call, next to the horizon the call itself named
MAX_CALL_HORIZON = 60
FLAT_BAND_PCT = 3.0  # a "flat" call is right when the move stays inside this band
TRADE_COST_PCT = 0.25  # assumed cost of one switch in the paper portfolio (fees and tax, rounded up)

PriceReader = Callable[[str, str, str], Optional[pd.DataFrame]]


def _norm(text: str) -> str:
    return "".join(str(text or "").split()).lower()


def verdict_base_id(security_key: str, trade_date: str) -> str:
    market, _, code = security_key.partition(":")
    return f"MV-{market}-{trade_date}-{code}"


def pick_id(market: str, day: str, video_id: str, speaker: str, name: str) -> str:
    tail = hashlib.sha256(f"{_norm(speaker)}|{_norm(name)}".encode("utf-8")).hexdigest()[:8]
    return f"BP-{market}-{day}-{video_id or 'novideo'}-{tail}"


class Book:
    """What the log already holds: forecasts by id, and which windows have an outcome."""

    def __init__(self, store: Store):
        self.store = store
        self.forecasts: Dict[str, Dict[str, Any]] = {}
        self.done: Set[Tuple[str, int]] = set()
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        for record in store.iter_records():
            self.see(record)

    def new_verdict_id(self, security_key: str, trade_date: str, run_id: str) -> Tuple[str, str]:
        """(forecast_id, rerun_of). A forced second run of the same day gets its own id."""
        base = verdict_base_id(security_key, trade_date)
        if base not in self.forecasts:
            return base, ""
        return f"{base}-r{run_id}", base

    def see(self, record: Dict[str, Any]) -> None:
        kind = record.get("type")
        if kind == "verdict":
            scoring = record.get("scoring") or {}
            # Records written before ids existed get the id they would have been given.
            forecast_id = record.get("forecast_id") or self.new_verdict_id(
                record.get("security", ""), record.get("trade_date", ""), record.get("run_id", ""))[0]
            sent = record.get("sent_verdict") or {}
            self.forecasts[forecast_id] = {
                "forecast_type": "verdict", "security": record.get("security", ""), "name": record.get("name", ""),
                "trade_date": record.get("trade_date", ""), "start_session": scoring.get("start_session", ""),
                "scored": bool(scoring.get("scored")), "new_sample": bool(scoring.get("new_sample")),
                "rerun_of": record.get("rerun_of", ""),
                "predicted": {key: sent.get(key) for key in (
                    "verdict", "outlook_5d", "outlook_20d", "probability_5d", "probability_20d")},
            }
        elif kind == "broadcast_pick":
            scoring = record.get("scoring") or {}
            self.forecasts[record["forecast_id"]] = {
                "forecast_type": "broadcast_pick", "security": record.get("security", ""),
                "name": record.get("name", ""), "trade_date": record.get("trade_date", ""),
                "start_session": scoring.get("start_session", ""), "scored": bool(scoring.get("scored")),
                "new_sample": bool(record.get("independent_sample")), "rerun_of": "",
                "episode_id": record.get("episode_id", ""), "who": record.get("who", ""),
                "stock": record.get("stock", ""),
                "predicted": {"claim_type": record.get("claim_type"), "tone": record.get("tone")},
            }
        elif kind == "ai_call":
            self.forecasts[record["forecast_id"]] = {
                "forecast_type": "ai_call", "security": record.get("security", ""), "name": record.get("name", ""),
                "trade_date": record.get("trade_date", ""), "start_session": "",
                "start_not_before": record.get("start_not_before", ""), "scored": bool(record.get("scored")),
                "new_sample": True, "rerun_of": "", "horizons": record.get("horizons_sessions") or [],
                "call": {key: record.get(key) for key in (
                    "direction", "action", "horizon_sessions", "move_pct", "invalid_above", "invalid_below")},
                "predicted": {key: record.get(key) for key in ("direction", "action", "confidence", "reasons")},
            }
        elif kind == "outcome":
            self.done.add((record.get("forecast_id", ""), int(record.get("horizon_sessions") or 0)))
        elif kind == "price_snapshot":
            self.snapshots[record.get("trade_date", "")] = record.get("files") or {}

    def append(self, trade_date: date, record: Dict[str, Any]) -> None:
        self.see(self.store.append(trade_date.isoformat(), record))


# -- broadcast picks --------------------------------------------------------------------
def record_picks(book: Book, market: str, trade_date: date, start_session: date, run_id: str, seen_at: str,
                 broadcast: Dict[str, Any]) -> int:
    """One record per pick of today's programmes. A pick already on file is left as first written."""
    if broadcast.get("status") != "ok" or broadcast.get("date") != trade_date.isoformat():
        return 0
    day = trade_date.isoformat()
    added = 0
    for pick in (broadcast.get("picks") or {}).get("today") or []:
        name, speaker = pick.get("name", ""), pick.get("speaker", "")
        forecast_id = pick_id(market, day, pick.get("video_id", ""), speaker, name)
        if not name or forecast_id in book.forecasts:
            continue
        code = pick.get("code", "") if pick.get("kind") == "stock" else ""
        claim_type = CLAIM_TYPES.get(pick.get("tone", ""), "mention")
        who = _norm(speaker) or _norm(pick.get("program", ""))
        stock = code or _norm(name)
        since = (trade_date - timedelta(days=EPISODE_DAYS)).isoformat()
        earlier = [row for row in book.forecasts.values()
                   if row["forecast_type"] == "broadcast_pick" and row["who"] == who and row["stock"] == stock
                   and since <= row["trade_date"] <= day]
        why_not = ""
        if claim_type not in SCORED_CLAIMS:
            why_not = "mention only"
        elif not code:
            why_not = "sector pick" if pick.get("kind") == "sector" else "no stock code"
        book.append(trade_date, {
            "type": "broadcast_pick", "schema": LEDGER_SCHEMA, "run_id": run_id, "forecast_id": forecast_id,
            "market": market, "trade_date": day, "first_seen_at": seen_at,
            "program": pick.get("program", ""), "video_id": pick.get("video_id", ""), "link": pick.get("link", ""),
            "video_time": pick.get("time", ""), "speaker": speaker, "affiliation": pick.get("affiliation", ""),
            "name": name, "code": code, "security": f"{market}:{code}" if code else "", "kind": pick.get("kind", ""),
            "who": who, "stock": stock,
            "tone": pick.get("tone", ""), "claim_type": claim_type, "claim": pick.get("claim", ""),
            "basis": pick.get("basis", ""), "condition": pick.get("condition", ""),
            "condition_known": bool(pick.get("condition")) if claim_type == "conditional" else None,
            "horizon_text": pick.get("horizon", ""), "has_numbers": bool(pick.get("has_numbers")),
            # Repeats inside an episode are kept, but only the first one counts as a sample.
            "episode_id": earlier[0]["episode_id"] if earlier else forecast_id,
            "independent_sample": not earlier,
            "scoring": {
                "scoring_version": SCORING_VERSION, "event": SCORING_EVENT,
                "start_session": start_session.isoformat(), "horizons_sessions": list(HORIZONS),
                "scored": not why_not, "why_not": why_not,
            },
        })
        added += 1
    return added


# -- AI opinion calls -------------------------------------------------------------------
def _number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number > 0 else None


def record_calls(book: Book, market: str, trade_date: date, start_session: date, run_id: str, seen_at: str,
                 calls: List[Dict[str, Any]], closes: Optional[Dict[str, float]] = None) -> int:
    """One record per forecast in today's AI opinion, in the order given. The first write stands:
    a later run of the same day cannot replace a call that is already on file."""
    day = trade_date.isoformat()
    counter: Dict[str, int] = {}
    added = 0
    for call in calls or []:
        key = str(call.get("security") or "")
        if not key.startswith(f"{market}:"):
            continue
        counter[key] = counter.get(key, 0) + 1
        forecast_id = f"AI-{market}-{day}-{key.partition(':')[2]}-{counter[key]}"
        if forecast_id in book.forecasts:
            continue
        direction = call.get("direction") if call.get("direction") in DIRECTIONS else ""
        try:
            horizon = int(call.get("horizon_sessions") or 0)
        except (TypeError, ValueError):
            horizon = 0
        horizon = horizon if 1 <= horizon <= MAX_CALL_HORIZON else 0
        after = str(call.get("start_after") or "")[:10]
        try:
            not_before = max(start_session, date.fromisoformat(after)) if after else start_session
        except ValueError:
            not_before = start_session
        why_not = "no direction" if not direction else ("no horizon" if not horizon else "")
        book.append(trade_date, {
            "type": "ai_call", "schema": LEDGER_SCHEMA, "run_id": run_id, "forecast_id": forecast_id,
            "market": market, "trade_date": day, "locked_at": seen_at,
            "security": key, "name": str(call.get("name") or ""),
            "direction": direction, "action": call.get("action") if call.get("action") in ACTIONS else "",
            "horizon_sessions": horizon, "start_not_before": not_before.isoformat(),
            "move_pct": _number(call.get("move_pct")),  # size of the move in percent, always positive
            "invalid_above": _number(call.get("invalid_above")), "invalid_below": _number(call.get("invalid_below")),
            "confidence": call.get("confidence") if call.get("confidence") in CONFIDENCES else "",
            "reasons": [tag for tag in call.get("reasons") or [] if tag in REASON_TAGS],
            "indicators": call.get("indicators") if isinstance(call.get("indicators"), dict) else {},
            "close": (closes or {}).get(key),  # inserted by the program, never taken from the AI
            "text": str(call.get("text") or ""), "model": str(call.get("model") or ""),
            "prompt_version": str(call.get("prompt_version") or ""),
            "verdict_id": verdict_base_id(key, day), "pick_id": str(call.get("pick_id") or ""),
            "scored": not why_not, "why_not": why_not,
            "horizons_sessions": sorted(set(CALL_HORIZONS) | {horizon}) if not why_not else [],
            "scoring": "buyer's return from the open of the first session on or after start_not_before",
        })
        added += 1
    return added


def judge_call(call: Dict[str, Any], stock: pd.DataFrame, start: date, horizon: int, stock_return: float) -> Dict[str, Any]:
    """How the call did over one window. ``own`` marks the horizon the call itself named;
    size and break conditions are judged on that window only."""
    direction = call.get("direction")
    if direction == "up":
        hit = stock_return > 0
    elif direction == "down":
        hit = stock_return < 0
    else:
        hit = abs(stock_return) < FLAT_BAND_PCT
    own = horizon == call.get("horizon_sessions")
    result: Dict[str, Any] = {"own_horizon": own, "direction_hit": hit}
    # What following the advice earned: a sell or wait that avoided a fall counts as a gain.
    if call.get("action") in ("sell", "wait"):
        result["advice_return_pct"] = -stock_return
    elif call.get("action") in ("buy", "hold"):
        result["advice_return_pct"] = stock_return
    if not own:
        return result
    rows = _from(stock, start).iloc[:horizon]
    entry = float(rows["Open"].iloc[0])
    moves = (rows["Close"].astype(float) / entry - 1.0) * 100.0
    size = call.get("move_pct")
    if size and direction in ("up", "down"):
        reached = moves >= size if direction == "up" else moves <= -size
        result["move_reached"] = bool(reached.any())
        result["move_reached_on_session"] = int(reached.values.argmax()) + 1 if reached.any() else None
    result["best_pct"], result["worst_pct"] = float(moves.max()), float(moves.min())
    broken = pd.Series(False, index=rows.index)
    if call.get("invalid_above"):
        broken |= rows["Close"].astype(float) > call["invalid_above"]
    if call.get("invalid_below"):
        broken |= rows["Close"].astype(float) < call["invalid_below"]
    if call.get("invalid_above") or call.get("invalid_below"):
        result["invalidated"] = bool(broken.any())
        result["invalidated_on_session"] = int(broken.values.argmax()) + 1 if broken.any() else None
    return result


def paper_trading(calls: List[Dict[str, Any]], stock: pd.DataFrame, as_of: date,
                  cost_pct: float = TRADE_COST_PCT) -> Optional[Dict[str, Any]]:
    """Following every buy/sell call of one stock, against simply holding it.

    Both start at the open of the first call's start session. A buy or hold call means "in",
    a sell or wait call means "out"; the switch happens at the open of that call's start
    session and costs ``cost_pct``. Calls are ``ai_call`` records. None until a call has started.
    """
    rows = _clip(stock, as_of)
    if rows is None or "Open" not in rows.columns:
        return None
    switches: List[Tuple[pd.Timestamp, bool]] = []
    for call in sorted(calls, key=lambda item: (item.get("start_not_before", ""), item.get("forecast_id", ""))):
        if call.get("action") not in ACTIONS or not call.get("start_not_before"):
            continue
        after = rows[rows.index >= pd.Timestamp(call["start_not_before"])]
        if len(after):
            switches.append((after.index[0], call["action"] in ("buy", "hold")))
    if not switches:
        return None
    first = switches[0][0]
    window = rows[rows.index >= first]
    opens, last_close = window["Open"].astype(float), float(window["Close"].iloc[-1])
    hold = (last_close / float(opens.iloc[0]) - 1.0) * 100.0
    value, holding, entry, trades = 1.0, False, 0.0, 0
    for when, want_in in switches:
        price = float(opens.loc[when])
        if want_in and not holding:
            holding, entry, trades = True, price, trades + 1
            value *= 1.0 - cost_pct / 100.0
        elif not want_in and holding:
            value *= price / entry * (1.0 - cost_pct / 100.0)
            holding, trades = False, trades + 1
    if holding:
        value *= last_close / entry
    return {
        "from": first.date().isoformat(), "to": window.index[-1].date().isoformat(), "calls": len(switches),
        "trades": trades, "followed_pct": (value - 1.0) * 100.0, "held_pct": hold, "cost_pct_per_trade": cost_pct,
        "in_position": holding,
    }


# -- prices -----------------------------------------------------------------------------
def _clip(frame: Optional[pd.DataFrame], trade_date: date) -> Optional[pd.DataFrame]:
    """Rows up to the report's trade date only: nothing later can enter a score or a file."""
    if frame is None or len(frame) == 0:
        return None
    rows = frame.sort_index()
    return rows[rows.index <= pd.Timestamp(trade_date)]


def _csv(frame: pd.DataFrame) -> str:
    rows = frame.copy()
    rows.index.name = "Date"
    return rows.to_csv(date_format="%Y-%m-%d", lineterminator="\n")


def save_prices(data_dir: Path, trade_date: date, frames: Dict[str, pd.DataFrame], run_id: str) -> Dict[str, Any]:
    """Write each table under ``prices/<day>/``. A file already there is never written over."""
    folder = Path(data_dir) / "prices" / trade_date.isoformat()
    files: Dict[str, Any] = {}
    for owner in sorted(frames):
        frame = _clip(frames[owner], trade_date)
        if frame is None or len(frame) == 0:
            continue
        data = _csv(frame).encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        path = folder / f"{owner.replace(':', '_')}.csv"
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            path = folder / f"{owner.replace(':', '_')}.{run_id}.csv"  # a later run saw different rows
        if not path.exists():
            folder.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        files[owner] = {
            "file": str(path.relative_to(data_dir)), "sha256": digest, "rows": len(frame),
            "first": frame.index[0].date().isoformat(), "last": frame.index[-1].date().isoformat(),
        }
    return files


def verify_prices(store: Store) -> List[str]:
    """Saved price files against the hashes in the log."""
    problems: List[str] = []
    for record in store.iter_records():
        if record.get("type") != "price_snapshot":
            continue
        for owner, item in (record.get("files") or {}).items():
            path = store.data_dir / item.get("file", "")
            if not path.is_file():
                problems.append(f"price file missing: {item.get('file')} ({owner})")
            elif hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256"):
                problems.append(f"price file changed: {item.get('file')} ({owner})")
    return problems


# -- outcomes ---------------------------------------------------------------------------
def _from(frame: pd.DataFrame, start: date) -> pd.DataFrame:
    return frame[frame.index >= pd.Timestamp(start)]


def _price(frame: pd.DataFrame, start: date, row: int, column: str) -> Optional[float]:
    value = _from(frame, start)[column].iloc[row]
    return None if pd.isna(value) else float(value)


def due_outcomes(book: Book, market: str, trade_date: date, frames: Dict[str, pd.DataFrame],
                 reader: Optional[PriceReader]) -> List[Dict[str, Any]]:
    """Outcome bodies for every window that is complete as of ``trade_date`` and has none yet.

    A window whose prices cannot be read today is left for a later run. Frames read here for
    picks are added to ``frames`` so the snapshot holds every row a score was computed from.
    """
    index = _clip(frames.get(market_key(market)), trade_date)
    if index is None or "Open" not in index.columns:
        return []
    results: List[Dict[str, Any]] = []
    for forecast_id, forecast in book.forecasts.items():
        key = forecast["security"]
        if not forecast["scored"] or not key.startswith(f"{market}:"):
            continue
        if forecast["forecast_type"] == "ai_call":
            # A call may start later than the next session ("buy again after the 24th").
            opened = _from(index, date.fromisoformat(forecast["start_not_before"]))
            if not len(opened):
                continue
            start = opened.index[0].date()
        elif forecast["start_session"]:
            start = date.fromisoformat(forecast["start_session"])
        else:
            continue
        horizons = forecast.get("horizons") or HORIZONS
        waiting = [h for h in horizons if (forecast_id, h) not in book.done and len(_from(index, start)) >= h]
        if not waiting:
            continue
        if key not in frames and reader is not None:
            try:
                read = reader(key.partition(":")[2], (start - timedelta(days=PICK_HISTORY_DAYS)).isoformat(),
                              trade_date.isoformat())
            except Exception as exc:
                logger.info("Price lookup for an outcome failed: %s", type(exc).__name__)
                read = None
            read = _clip(read, trade_date)
            # A table that stops short of the index's last day is a late feed, not a halt: try again later.
            if read is not None and len(read) and read.index[-1] == index.index[-1]:
                frames[key] = read
        stock = _clip(frames.get(key), trade_date)
        if stock is None:
            continue
        for horizon in waiting:
            result = score_window(stock, index, start, horizon)
            body = {
                "type": "outcome", "schema": LEDGER_SCHEMA, "forecast_id": forecast_id,
                "forecast_type": forecast["forecast_type"], "security": key, "name": forecast["name"],
                "forecast_date": forecast["trade_date"], "scored_on": trade_date.isoformat(),
                "new_sample": forecast["new_sample"], "rerun_of": forecast["rerun_of"],
                "predicted": forecast["predicted"], **result,
            }
            if result["status"] == "scored":
                body["prices"] = {
                    "stock_open": _price(stock, start, 0, "Open"), "stock_close": _price(stock, start, horizon - 1, "Close"),
                    "index_open": _price(index, start, 0, "Open"), "index_close": _price(index, start, horizon - 1, "Close"),
                }
                if forecast["forecast_type"] == "ai_call":
                    body["call_result"] = judge_call(forecast["call"], stock, start, horizon, result["stock_return_pct"])
            else:
                # The index has the whole window and the stock's table is current, so waiting will not help.
                body["status"] = "unscorable"
                covered = stock.index[0] <= pd.Timestamp(start) and index.index[0] <= pd.Timestamp(start)
                body["reason"] = "sessions do not line up or a price is empty" if covered else "window start is not on file"
            results.append(body)
    return results


def update(book: Book, market: str, trade_date: date, start_session: date, run_id: str, seen_at: str,
           frames: Dict[str, pd.DataFrame], broadcast: Dict[str, Any], reader: Optional[PriceReader],
           basis: str = "", ai_calls: Optional[List[Dict[str, Any]]] = None) -> Dict[str, int]:
    """Today's ledger work, in the order that keeps every score traceable to a saved file."""
    frames = dict(frames)
    picks = record_picks(book, market, trade_date, start_session, run_id, seen_at, broadcast)
    closes = {}
    for key, frame in frames.items():
        rows = _clip(frame, trade_date)
        if rows is not None and len(rows) and "Close" in rows.columns and not pd.isna(rows["Close"].iloc[-1]):
            closes[key] = float(rows["Close"].iloc[-1])
    calls = record_calls(book, market, trade_date, start_session, run_id, seen_at, ai_calls or [], closes)
    outcomes = due_outcomes(book, market, trade_date, frames, reader)
    files = save_prices(book.store.data_dir, trade_date, frames, run_id)
    if files and files != book.snapshots.get(trade_date.isoformat()):
        book.append(trade_date, {
            "type": "price_snapshot", "schema": LEDGER_SCHEMA, "run_id": run_id,
            "trade_date": trade_date.isoformat(), "saved_at": seen_at, "basis": basis, "files": files,
        })
    for body in outcomes:
        body["run_id"] = run_id
        body["price_files"] = {
            "stock": files.get(body["security"], {}).get("sha256", ""),
            "index": files.get(market_key(market), {}).get("sha256", ""),
        }
        book.append(trade_date, body)
    return {"picks": picks, "ai_calls": calls, "outcomes": len(outcomes), "price_files": len(files)}
