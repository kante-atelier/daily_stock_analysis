# -*- coding: utf-8 -*-
from datetime import date

import numpy as np
import pandas as pd

from src.change_report import review_conditions as rc


def frames(last_jump=0.0):
    days = pd.bdate_range("2026-05-01", periods=150)
    rng = np.random.default_rng(7)
    index = pd.DataFrame({"Close": 100 * np.cumprod(1 + rng.normal(0, 0.01, 150))}, index=days)
    moves = rng.normal(0, 0.01, 150)
    moves[-1] += last_jump
    stock = pd.DataFrame({"Close": 50 * np.cumprod(1 + moves)}, index=days)
    return stock, index, days


def test_thresholds_are_fixed_at_issue_and_checked_today():
    stock, index, days = frames()
    issued, today = days[-10].date(), days[-1].date()
    quiet = rc.check(stock, index, issued, today)
    assert quiet["status"] == "ok" and quiet["met"] is False and quiet["sessions"] == 120
    jumped = rc.check(*frames(last_jump=0.2)[:2], issued, today)
    assert jumped["day"]["met"] is True and jumped["day"]["limit"] == quiet["day"]["limit"]
    assert "충족 · 근거를 다시 확인" in rc.lines(jumped)[0] and rc.lines({"status": "missing"}) == []


def test_missing_today_or_short_history_is_missing():
    stock, index, days = frames()
    assert rc.check(stock.iloc[:-1], index, days[-10].date(), days[-1].date())["status"] == "missing"
    assert rc.check(stock.iloc[-30:], index.iloc[-30:], days[-1].date(), days[-1].date())["status"] == "missing"
    assert rc.check(None, index, days[-1].date(), days[-1].date())["status"] == "missing"
