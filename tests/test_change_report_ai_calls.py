# -*- coding: utf-8 -*-
"""AI opinion calls in the forecast ledger: locked first, scored on what a buyer earned."""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from src.change_report import forecast_ledger
from src.change_report.store import Store


def frame(opens):
    days = pd.bdate_range(start="2026-12-01", periods=len(opens))
    return pd.DataFrame({"Open": opens, "Close": [value + 1.0 for value in opens], "Volume": [1000.0] * len(opens)}, index=days)


# Sessions from Dec 1 (Tue). The stock falls from 100 to 82 and then recovers; the index stays near 1000.
STOCK = frame([100, 100, 98, 95, 90, 86, 82, 84, 88, 92, 96, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144, 148, 152])
INDEX = frame([1000.0 + i for i in range(25)])
FRAMES = {"KR:005930": STOCK, "KR:MARKET": INDEX}


def call(**overrides):
    base = {"security": "KR:005930", "name": "삼성전자", "direction": "down", "action": "sell", "horizon_sessions": 4,
            "move_pct": 10, "invalid_above": 103.0, "confidence": "보통", "reasons": ["chart_bollinger", "industry", "made_up"],
            "indicators": {"rsi14": 71.2}, "text": "4거래일 안에 10% 넘게 빠질 것으로 봅니다.", "model": "m", "prompt_version": "p1"}
    return {**base, **overrides}


def update(book, day, calls=None):
    trade_date = date(2026, 12, day)
    following = (pd.Timestamp(trade_date) + pd.offsets.BDay(1)).date()
    return forecast_ledger.update(book, "KR", trade_date, following, f"run{day}", f"2026-12-{day:02d}T20:05:00+09:00",
                                  FRAMES, {}, None, ai_calls=calls)


def outcomes(store, forecast_id):
    return {record["horizon_sessions"]: record for record in store.iter_records()
            if record["type"] == "outcome" and record["forecast_id"] == forecast_id}


def test_calls_are_locked_once_and_scored_on_the_buyers_return(tmp_path):
    store = Store(tmp_path)
    book = forecast_ledger.Book(store)
    calls = [call(), call(direction="up", action="buy", horizon_sessions=10, start_after="2026-12-09", move_pct=None,
                          invalid_above=None, invalid_below=80.0),
             call(direction="sideways", horizon_sessions=5), call(security="US:AAPL")]
    assert update(book, 2, calls)["ai_calls"] == 3  # another market's call is not this ledger's
    # A second run of the same day, even with a changed opinion, cannot replace what is on file.
    assert update(forecast_ledger.Book(store), 2, [call(direction="up", action="buy")])["ai_calls"] == 0
    records = [record for record in store.iter_records() if record["type"] == "ai_call"]
    first, later, vague = records
    assert first["forecast_id"] == "AI-KR-2026-12-02-005930-1" and first["direction"] == "down"
    assert first["close"] == 101.0 and first["reasons"] == ["chart_bollinger", "industry"]  # close from the price table
    assert first["start_not_before"] == "2026-12-03" and first["horizons_sessions"] == [1, 4, 5, 20]
    assert first["verdict_id"] == "MV-KR-2026-12-02-005930" and first["indicators"] == {"rsi14": 71.2}
    assert later["start_not_before"] == "2026-12-09" and later["horizons_sessions"] == [1, 5, 10, 20]
    assert (vague["scored"], vague["why_not"], vague["horizons_sessions"]) == (False, "no direction", [])

    # Dec 3 is session 1 (open 98). Nothing is scored until a window is complete.
    book = forecast_ledger.Book(store)
    update(book, 3)
    assert set(outcomes(store, first["forecast_id"])) == {1}
    update(book, 8)  # sessions Dec 3, 4, 7, 8: the call's own four sessions are in
    own = outcomes(store, first["forecast_id"])[4]
    assert own["status"] == "scored" and own["start_session"] == "2026-12-03" and own["end_session"] == "2026-12-08"
    assert own["stock_return_pct"] == pytest.approx((87.0 / 98.0 - 1) * 100) and own["prices"]["stock_open"] == 98.0
    result = own["call_result"]
    assert result["own_horizon"] and result["direction_hit"] and result["move_reached"]
    assert result["move_reached_on_session"] == 4 and result["invalidated"] is False
    assert result["advice_return_pct"] == pytest.approx(-own["stock_return_pct"])  # selling avoided the fall
    assert own["price_files"]["stock"] and own["predicted"]["reasons"] == ["chart_bollinger", "industry"]
    assert outcomes(store, first["forecast_id"])[1]["call_result"] == {
        "own_horizon": False, "direction_hit": False, "advice_return_pct": pytest.approx(-(99.0 / 98.0 - 1) * 100)}  # day one rose

    # The later call starts on Dec 9 (open 82), not on the session after it was written.
    update(book, 22)
    rebound = outcomes(store, later["forecast_id"])[10]
    assert rebound["start_session"] == "2026-12-09" and rebound["prices"]["stock_open"] == 82.0
    assert rebound["call_result"]["direction_hit"] and rebound["call_result"]["invalidated"] is False
    assert "move_reached" not in rebound["call_result"]  # no size was named, so none is judged
    before = len(list(store.iter_records()))
    update(book, 22)
    assert len(list(store.iter_records())) == before  # nothing is scored twice
    assert store.verify_chain() == (True, []) and forecast_ledger.verify_prices(store) == []


def test_a_broken_call_is_marked_with_the_session_it_broke_on(tmp_path):
    store = Store(tmp_path)
    book = forecast_ledger.Book(store)
    update(book, 9, [call(direction="down", action="sell", horizon_sessions=5, move_pct=5, invalid_above=90.0)])
    update(book, 16)
    own = outcomes(store, "AI-KR-2026-12-09-005930-1")[5]
    result = own["call_result"]
    assert result["direction_hit"] is False and result["move_reached"] is False
    assert (result["invalidated"], result["invalidated_on_session"]) == (True, 3)  # from Dec 10: closes 85, 89, 93
    assert result["advice_return_pct"] < 0  # selling here missed the rise


def test_paper_trading_follows_the_calls_and_compares_with_holding():
    calls = [
        {"forecast_id": "a", "action": "buy", "start_not_before": "2026-12-01"},
        {"forecast_id": "b", "action": "sell", "start_not_before": "2026-12-03"},
        {"forecast_id": "c", "action": "wait", "start_not_before": "2026-12-04"},  # already out: no trade
        {"forecast_id": "d", "action": "buy", "start_not_before": "2026-12-09"},
        {"forecast_id": "e", "action": "buy", "start_not_before": "2027-01-05"},  # not started yet
    ]
    result = forecast_ledger.paper_trading(calls, STOCK, date(2026, 12, 15), cost_pct=0.0)
    # In at 100, out at 98, back in at 82, last close Dec 15 = 97.
    assert result["trades"] == 3 and result["in_position"] and result["calls"] == 4
    assert result["followed_pct"] == pytest.approx((98 / 100 * 97 / 82 - 1) * 100)
    assert result["held_pct"] == pytest.approx(-3.0) and (result["from"], result["to"]) == ("2026-12-01", "2026-12-15")
    with_cost = forecast_ledger.paper_trading(calls, STOCK, date(2026, 12, 15))
    assert with_cost["followed_pct"] < result["followed_pct"]
    assert forecast_ledger.paper_trading([calls[-1]], STOCK, date(2026, 12, 15)) is None
