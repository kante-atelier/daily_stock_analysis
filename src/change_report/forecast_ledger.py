# -*- coding: utf-8 -*-
"""Forecast ledger: one id per forecast, outcomes as their own records, and the prices behind them.

Three things are added to the hash-chained log (``Store``); nothing already written is changed:

* ``forecast_id`` on every verdict, and one ``broadcast_pick`` record per pick heard on a programme;
* ``price_snapshot``: the day's price tables saved as files, with their sha256 in the log;
* ``outcome``: the result of a 5 or 20 session window, written once, when the window is complete.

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
        if not forecast["scored"] or not forecast["start_session"] or not key.startswith(f"{market}:"):
            continue
        start = date.fromisoformat(forecast["start_session"])
        waiting = [h for h in HORIZONS if (forecast_id, h) not in book.done and len(_from(index, start)) >= h]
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
            else:
                # The index has the whole window and the stock's table is current, so waiting will not help.
                body["status"] = "unscorable"
                covered = stock.index[0] <= pd.Timestamp(start) and index.index[0] <= pd.Timestamp(start)
                body["reason"] = "sessions do not line up or a price is empty" if covered else "window start is not on file"
            results.append(body)
    return results


def update(book: Book, market: str, trade_date: date, start_session: date, run_id: str, seen_at: str,
           frames: Dict[str, pd.DataFrame], broadcast: Dict[str, Any], reader: Optional[PriceReader],
           basis: str = "") -> Dict[str, int]:
    """Today's ledger work, in the order that keeps every score traceable to a saved file."""
    frames = dict(frames)
    picks = record_picks(book, market, trade_date, start_session, run_id, seen_at, broadcast)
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
    return {"picks": picks, "outcomes": len(outcomes), "price_files": len(files)}
