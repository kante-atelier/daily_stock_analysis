#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""멀린 테크놀로지 백테스트 (별칭: 시험 항해): test techniques on history, follow them daily, write the vault pages.

Examples
--------
python scripts/merlin_signal_lab.py fetch            # 10 years of daily prices for the 200 largest KOSPI stocks
python scripts/merlin_signal_lab.py audit            # faults in the saved price tables
python scripts/merlin_signal_lab.py backtest         # test every registered technique -> base_rates.json
python scripts/merlin_signal_lab.py daily            # today's firings across the universe, and which techniques still work
python scripts/merlin_signal_lab.py pages --out DIR  # write the 멀린 테크놀로지 pages under DIR
python scripts/merlin_signal_lab.py overseas         # US chip/AI stocks overnight -> Samsung, SK hynix next day
python scripts/merlin_signal_lab.py regimes          # when each technique worked, by half-year and market state
python scripts/merlin_signal_lab.py voyage --out DIR # 시험 항해: every step above in order (the nightly schedule)
python scripts/merlin_signal_lab.py eras             # internet era vs AI era on Nasdaq, SOX, KOSPI, Samsung

No AI is called and nothing is sent. Files go under <data dir>/signal_lab/.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logger = logging.getLogger("merlin_signal_lab")


def _load_frames(folder: Path) -> Dict[str, Any]:
    import pandas as pd

    return {path.stem: pd.read_csv(path, index_col=0, parse_dates=True) for path in sorted(folder.glob("*.csv"))}


def _save(path: Path, body: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")


def _read(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def fetch(lab: Path, top: int, years: int, watchlist) -> int:
    import FinanceDataReader as fdr

    basis = f"KOSPI market cap top {top}"
    try:
        listing = fdr.StockListing("KOSPI")
        listing = listing[listing["Marcap"].notna()].sort_values("Marcap", ascending=False)
        codes = [str(code) for code in listing["Code"].head(top)]
    except Exception as exc:  # KRX sometimes answers the listing call with an HTML page
        saved = _read(lab / "universe.json")
        codes = [str(code) for code in saved.get("codes", [])][:top]
        if not codes:
            logger.error("KOSPI listing failed (%s) and no saved universe to fall back on", type(exc).__name__)
            return 1
        basis = f"saved universe from {saved.get('to', '?')} (KOSPI listing failed: {type(exc).__name__})"
        logger.warning("KOSPI listing failed (%s): using the %d saved codes", type(exc).__name__, len(codes))
    codes += [code for code, _ in watchlist if code not in codes]
    end = date.today()
    start = end - timedelta(days=365 * years + 30)
    prices = lab / "prices"
    prices.mkdir(parents=True, exist_ok=True)
    failed = []
    for symbol in codes + ["KS11"]:
        try:
            frame = fdr.DataReader(symbol, start.isoformat(), end.isoformat())
        except Exception as exc:
            logger.warning("Price fetch failed for %s: %s", symbol, type(exc).__name__)
            failed.append(symbol)
            continue
        if frame is None or not len(frame):
            failed.append(symbol)
            continue
        target = (lab / "index.csv") if symbol == "KS11" else prices / f"{symbol}.csv"
        frame.to_csv(target)
    _save(lab / "universe.json", {
        "basis": f"{basis} on {end.isoformat()} plus the watchlist (a current list: delisted stocks are absent)",
        "source": "FinanceDataReader (stock rows are the KRX+NXT combined day since NXT opened)",
        "from": start.isoformat(), "to": end.isoformat(), "codes": [c for c in codes if c not in failed], "failed": failed,
    })
    logger.info("Saved %d price tables, %d failed", len(codes) + 1 - len(failed), len(failed))
    return 0 if len(failed) <= len(codes) // 10 else 1


def _us_history(symbol: str):
    import yfinance as yf

    frame = yf.Ticker(symbol).history(period="max", auto_adjust=True)
    if frame is None or not len(frame):
        return None
    if frame.index.tz is not None:
        frame.index = frame.index.tz_localize(None)
    frame.index = frame.index.normalize()
    return frame[["Open", "High", "Low", "Close", "Volume"]]


def overseas_study(lab: Path, settings, rules) -> int:
    import pandas as pd

    from src.change_report.signal_lab import overseas

    us_dir = lab / "us"
    us_dir.mkdir(parents=True, exist_ok=True)
    us = {}
    for symbol in overseas.US_SYMBOLS:
        try:
            frame = _us_history(symbol)
        except Exception as exc:
            logger.warning("US fetch failed for %s: %s", symbol, type(exc).__name__)
            frame = None
        if frame is None:
            continue
        frame.to_csv(us_dir / f"{symbol.lstrip('^')}.csv")
        us[symbol] = frame
    index_path = lab / "index.csv"
    index = pd.read_csv(index_path, index_col=0, parse_dates=True) if index_path.exists() else None
    names = dict(settings.watchlist)
    out = {"ai_era_start": overseas.AI_ERA_START, "us_names": overseas.US_SYMBOLS, "stocks": {}}
    for code in ("005930", "000660"):
        path = lab / "prices" / f"{code}.csv"
        if not path.exists():
            logger.warning("No price table for %s: run fetch first", code)
            continue
        stock = pd.read_csv(path, index_col=0, parse_dates=True)
        out["stocks"][code] = {"name": names.get(code, code), "against": {
            symbol: overseas.study(stock, index, frame, rules=rules) for symbol, frame in us.items()}}
    out["generated_on"] = date.today().isoformat()
    _save(lab / "overseas.json", out)
    logger.info("Overseas study: %d US series, %d Korean stocks", len(us), len(out["stocks"]))
    return 0 if us and out["stocks"] else 1


def era_study(lab: Path) -> int:
    import FinanceDataReader as fdr

    from src.change_report.signal_lab import eras

    series = {}
    for label, symbol in (("나스닥", "^IXIC"), ("필라델피아 반도체지수", "^SOX")):
        try:
            frame = _us_history(symbol)
        except Exception as exc:
            logger.warning("Era fetch failed for %s: %s", symbol, type(exc).__name__)
            frame = None
        if frame is not None:
            series[label] = frame["Close"]
    for label, symbol in (("코스피", "KS11"), ("삼성전자", "005930"), ("SK하이닉스", "000660")):
        try:
            frame = fdr.DataReader(symbol, "1990-01-01")
        except Exception as exc:
            logger.warning("Era fetch failed for %s: %s", symbol, type(exc).__name__)
            frame = None
        if frame is not None and len(frame):
            series[label] = frame["Close"]
    result = eras.compare(series)
    result["generated_on"] = date.today().isoformat()
    _save(lab / "eras.json", result)
    logger.info("Era comparison on %d series", len(series))
    return 0 if series else 1


VOYAGE_STEPS = ("fetch", "audit", "backtest", "regimes", "overseas", "eras", "daily", "pages")


def voyage(lab: Path, out: str) -> int:
    """시험 항해: run every step as its own process so one failure does not stop the rest."""
    import fcntl
    import subprocess
    import time

    lab.mkdir(parents=True, exist_ok=True)
    lock = open(lab / ".voyage.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.error("Another voyage is running: skipped")
        return 1
    started = time.time()
    steps = []
    for step in VOYAGE_STEPS:
        command = [sys.executable, str(Path(__file__).resolve()), step] + (["--out", out] if step == "pages" and out else [])
        begun = time.time()
        code = subprocess.run(command, cwd=str(ROOT)).returncode
        steps.append({"step": step, "exit": code, "seconds": round(time.time() - begun, 1)})
        logger.info("Voyage step %s exit %d", step, code)
    body = {"started": date.today().isoformat(), "minutes": round((time.time() - started) / 60.0, 1),
            "steps": steps, "failed": [row["step"] for row in steps if row["exit"] != 0]}
    _save(lab / "voyage.json", body)
    with open(lab / "voyage_log.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(body, ensure_ascii=False) + "\n")
    return 0 if not body["failed"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Merlin signal lab")
    parser.add_argument("command", choices=("fetch", "audit", "backtest", "daily", "pages", "overseas", "eras", "regimes", "voyage"))
    parser.add_argument("--top", type=int, default=200, help="fetch: how many of the largest KOSPI stocks")
    parser.add_argument("--years", type=int, default=10, help="fetch: years of history")
    parser.add_argument("--date", default="", help="daily: trade date (default: the last date in the index table)")
    parser.add_argument("--out", default="", help="pages, voyage: folder that will hold the 멀린 테크놀로지 folder")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

    import pandas as pd

    from src.change_report.settings import Settings
    from src.change_report.signal_lab import backtest, conditions, costs, daily, pages, price_audit, scoreboard
    from src.change_report.store import Store

    settings = Settings.from_env()
    lab = Path(settings.data_dir) / "signal_lab"
    registry = conditions.load_registry()
    watch_codes = [code for code, _ in settings.watchlist]

    if args.command == "voyage":
        return voyage(lab, args.out)
    if args.command == "fetch":
        return fetch(lab, args.top, args.years, settings.watchlist)
    if args.command == "overseas":
        return overseas_study(lab, settings, registry["rules"])
    if args.command == "eras":
        return era_study(lab)

    frames = _load_frames(lab / "prices")
    if not frames:
        logger.error("No price tables under %s: run fetch first", lab / "prices")
        return 1

    if args.command == "audit":
        index_path = lab / "index.csv"
        calendar = pd.read_csv(index_path, index_col=0, parse_dates=True).index if index_path.exists() else None
        report = {code: price_audit.audit(frame, calendar) for code, frame in frames.items()}
        faulty = {code: body for code, body in report.items() if body["faults"]}
        _save(lab / "audit.json", {"stocks": len(report), "stocks_with_faults": len(faulty), "faults": faulty})
        logger.info("Audited %d tables, %d with faults", len(report), len(faulty))
    elif args.command == "backtest":
        results = backtest.run(frames, registry, watch_codes)
        results["generated_on"] = date.today().isoformat()
        _save(lab / "base_rates.json", results)
        adopted = sum(1 for body in results["techniques"].values() for row in body["horizons"].values()
                      if row["status"] == backtest.ADOPTED)
        logger.info("Tested %d hypotheses on %d stocks, %d adopted", results.get("hypotheses_tested", 0),
                    results["universe"], adopted)
    elif args.command == "regimes":
        from src.change_report.signal_lab import regimes

        index_path = lab / "index.csv"
        index = pd.read_csv(index_path, index_col=0, parse_dates=True) if index_path.exists() else None
        found = regimes.run(backtest.build_panel(frames, registry), registry, index)
        found["generated_on"] = date.today().isoformat()
        _save(lab / "regimes.json", found)
        logger.info("Regimes: %d half-years, %d state hypotheses", len(found["periods"]), found.get("state_hypotheses", 0))
    elif args.command == "daily":
        last = max(frame.index.max() for frame in frames.values()).date()
        trade_date = date.fromisoformat(args.date) if args.date else last
        signals = daily.firing(frames, trade_date, registry)
        written = daily.record(settings.data_dir, trade_date, signals, frames, registry)
        _save(lab / "live.json", daily.live(frames, registry))
        logger.info("Firings on %s: %d stocks (%s)", trade_date, len(signals), "saved" if written else "already on file")
    else:
        records = list(Store(settings.data_dir).iter_records())
        grades = scoreboard.calibration(records)
        board = {"sources": scoreboard.sources(records, costs.round_trip_pct(registry["rules"])),
                 "calibration": grades, "weights": scoreboard.weights(grades, registry["rules"])}
        _save(lab / "scoreboard.json", board)
        built = pages.build(registry, _read(lab / "base_rates.json"), _read(lab / "live.json"), board, date.today().isoformat())
        written = pages.write(built, Path(args.out) if args.out else lab / "pages")
        logger.info("Wrote %d pages under %s", len(written), written[0].parents[1] if written else "-")
    return 0


if __name__ == "__main__":
    sys.exit(main())
