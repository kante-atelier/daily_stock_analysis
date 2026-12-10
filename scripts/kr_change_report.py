#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run the daily "what changed since yesterday" report.

Examples
--------
python scripts/kr_change_report.py                 # scheduled run (sends to Telegram)
python scripts/kr_change_report.py --dry-run       # print the report, send/save nothing
python scripts/kr_change_report.py --dry-run --no-ai   # data only, no AI cost
python scripts/kr_change_report.py --force         # run outside report hours / re-send
python scripts/kr_change_report.py --verify-log    # check the verdict log was not edited
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily change report")
    parser.add_argument("--market", default="KR")
    parser.add_argument("--dry-run", action="store_true", help="print only; no send, no log, no state")
    parser.add_argument("--no-ai", action="store_true", help="skip AI analysis (facts only)")
    parser.add_argument("--force", action="store_true", help="ignore trading-hours and already-sent checks")
    parser.add_argument("--weekly", action="store_true", help="make the weekly edition now, whatever the day is")
    parser.add_argument("--verify-log", action="store_true", help="verify the verdict log hash chain and saved price files")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass

    from src.change_report.report import render_plain
    from src.change_report.runner import run
    from src.change_report.settings import Settings
    from src.change_report.store import Store

    if args.verify_log:
        from src.change_report.forecast_ledger import verify_prices

        store = Store(Settings.from_env().data_dir)
        ok, problems = store.verify_chain()
        problems += verify_prices(store)  # saved price files against the hashes in the log
        ok = ok and not problems
        print("verdict log OK" if ok else "verdict log BROKEN:\n" + "\n".join(problems))
        return 0 if ok else 1

    outcome = run(args.market, force=args.force, dry_run=args.dry_run, use_ai=not args.no_ai, weekly=args.weekly)
    if args.dry_run and outcome.messages:
        print(render_plain(outcome.messages))
    print(f"status={outcome.status} trade_date={outcome.trade_date} reason={outcome.reason} usage={outcome.usage}")
    return 0 if outcome.ok else 1


if __name__ == "__main__":
    sys.exit(main())
