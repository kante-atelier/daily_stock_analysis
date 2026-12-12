# -*- coding: utf-8 -*-
"""Signal lab: techniques are tested on history, costs decide whether an edge is worth a trade."""

from __future__ import annotations


import numpy as np
import pandas as pd
import pytest

from src.change_report import scoring, shadow_rules
from src.change_report.signal_lab import backtest, conditions, costs, daily, pages, price_audit, scoreboard

REGISTRY = conditions.load_registry()
DAYS = pd.bdate_range(start="2019-01-01", periods=1500)


def make_stock(seed: int, rebound: float = 0.0) -> pd.DataFrame:
    """A random walk. With ``rebound`` each of the 5 sessions after a 5% fall drifts up by that much."""
    rng = np.random.default_rng(seed)
    changes = rng.normal(0.0, 0.02, len(DAYS))
    boost = 0
    for index in range(len(DAYS)):
        if boost:
            changes[index] += rebound
            boost -= 1
        if changes[index] <= -0.05:
            boost = 5
    close = 10000.0 * np.cumprod(1.0 + changes)
    open_ = np.concatenate([[10000.0], close[:-1]])  # opens at the previous close
    return pd.DataFrame({
        "Open": open_, "High": np.maximum(open_, close) * 1.002, "Low": np.minimum(open_, close) * 0.998,
        "Close": close, "Volume": rng.integers(1000, 2000, len(DAYS)).astype(float),
    }, index=DAYS)


@pytest.fixture(scope="module")
def universe():
    return {f"{code:06d}": make_stock(code, rebound=0.006) for code in range(1, 61)}


@pytest.fixture(scope="module")
def results(universe):
    return backtest.run(universe, REGISTRY, watchlist=["000001"])


def test_flags_never_use_later_rows(universe):
    frame = universe["000001"]
    whole = conditions.flags(frame, REGISTRY)
    cut = conditions.flags(frame.iloc[:900], REGISTRY)
    assert whole.iloc[:900].equals(cut)


def test_first_day_conditions_fire_once_per_run():
    close = [100.0] * 30 + [90.0, 89.0, 88.0] + [100.0] * 5
    frame = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": [1.0] * len(close)},
                         index=pd.bdate_range("2026-01-01", periods=len(close)))
    flags = conditions.flags(frame, REGISTRY)
    assert flags["ma20_cross_down"].sum() == 1 and bool(flags["ma20_cross_down"].iloc[30])
    assert flags["drop5_day"].sum() == 1  # only the 10% fall, not the days that stayed low


def test_forward_return_is_the_ledger_window(universe):
    frame = universe["000002"]
    forward = backtest.forward_returns(conditions.clean(frame), [5])
    start = frame.index[101].date()  # an event on row 100 is bought at the open of row 101
    assert forward["fwd_5"].iloc[100] == pytest.approx(scoring.window_return(frame, start, 5))


def test_a_planted_rebound_is_adopted_and_noise_is_not(results):
    drop = results["techniques"]["drop5_day"]["horizons"]["5"]
    assert drop["status"] == backtest.ADOPTED
    assert drop["excess_pct"] > 2.0 and drop["validation"]["t"] > 2.0
    assert drop["worth_trading"] and drop["edge_after_cost_pct"] == pytest.approx(drop["edge_pct"] - 0.33)
    cross = results["techniques"]["ma60_cross_up"]["horizons"]["5"]
    assert cross["status"] != backtest.ADOPTED
    assert results["hypotheses_tested"] >= len(REGISTRY["techniques"]) * 3


def test_a_down_technique_needs_a_negative_excess():
    stats = {"events": 500, "excess_pct": 1.0, "t": 4.0}
    assert backtest._decide("down", stats, stats, 2.0, REGISTRY["rules"]) == backtest.REJECTED
    assert backtest._decide("up", stats, stats, 2.0, REGISTRY["rules"]) == backtest.ADOPTED
    few = {**stats, "events": 20}
    assert backtest._decide("up", stats, few, 2.0, REGISTRY["rules"]) == backtest.INSUFFICIENT


def test_costs_and_the_action_threshold():
    rules = REGISTRY["rules"]
    assert costs.round_trip_pct(rules) == pytest.approx(0.33)
    assert costs.action_threshold_pct(rules) == pytest.approx(0.66)
    assert not costs.worth_trading(0.5, rules) and costs.worth_trading(0.7, rules) and not costs.worth_trading(None, rules)


def test_daily_firing_skips_a_stale_table_and_records_once(universe, results, tmp_path):
    frames = {"000001": universe["000001"], "000002": universe["000002"].iloc[:-1]}  # the second one has no row today
    panel = conditions.flags(universe["000001"], REGISTRY)
    day = panel.index[panel["drop5_day"]][-1].date()
    frames["000002"] = universe["000002"][universe["000002"].index < pd.Timestamp(day)]
    signals = daily.firing(frames, day, REGISTRY)
    assert "drop5_day" in signals["000001"] and "000002" not in signals
    assert daily.record(tmp_path, day, signals, frames, REGISTRY) is not None
    assert daily.record(tmp_path, day, signals, frames, REGISTRY) is None  # first write stands
    lines = daily.base_rate_lines("000001", signals["000001"], results, REGISTRY)
    assert any("하루 5% 이상 급락" in line and "검증 통과" in line and "이 종목만 보면" in line for line in lines)
    assert "하루 5% 이상 급락" in daily.note_line("000001", signals["000001"], "up", results, REGISTRY)
    assert daily.note_line("000001", ["drop5_day"], "down", results, REGISTRY) == ""


def test_live_waits_for_enough_events(universe):
    state = daily.live(universe, REGISTRY)
    assert state == {} or all(row["state"] == daily.WAITING for by in state.values() for row in by.values())
    old = {**REGISTRY, "registered": "2019-01-01"}
    assert daily.live(universe, old)["drop5_day"]["5"]["state"] == daily.LIVE


def test_price_audit_names_an_unadjusted_split_and_source_gaps(universe):
    frame = universe["000003"].copy()
    frame.iloc[700:, :4] *= 0.5  # a 2-for-1 split the series was not adjusted for
    frame.iloc[10, frame.columns.get_loc("Close")] = 0.0
    report = price_audit.audit(frame, calendar=DAYS.insert(0, pd.Timestamp("2018-12-31")))
    assert report["faults"]["move_beyond_daily_limit"]["first"] == [str(frame.index[700].date())]
    assert report["faults"]["empty_or_non_positive"]["count"] == 1 and "missing_session" not in report["faults"]
    other = universe["000003"].copy()
    other.iloc[-1, other.columns.get_loc("Close")] *= 1.0013
    gap = price_audit.compare(universe["000003"], other)
    assert gap["days_differing"] == 1 and gap["largest_gap_pct"] == pytest.approx(0.13, abs=0.01)


def outcome(kind, predicted, horizon, stock_return, **extra):
    return {"type": "outcome", "status": "scored", "forecast_type": kind, "predicted": predicted, "horizon_sessions": horizon,
            "stock_return_pct": stock_return, "new_sample": True, "security": "KR:005930", "forecast_date": "2026-12-01", **extra}


def test_scoreboard_scores_every_voice_on_the_followed_return():
    records = [
        {"type": "verdict", "security": "KR:005930", "trade_date": "2026-12-01",
         "shadow_rules": {"rsi_reversal_5d": {"state": "fired"}, "donchian_breakout_20d": {"state": "not_fired"}}},
        outcome("verdict", {"outlook_5d": "낮음"}, 5, -2.0),
        outcome("verdict", {"outlook_5d": "비슷함"}, 5, 1.0, forecast_date="2026-12-02"),
        outcome("ai_call", {"direction": "up", "confidence": "높음"}, 5, -2.0,
                call_result={"own_horizon": True, "advice_return_pct": -2.0}),
        outcome("broadcast_pick", {}, 5, 3.0),
        outcome("broadcast_pick", {}, 5, 9.0, new_sample=False),
    ]
    board = scoreboard.sources(records, cost_pct=0.33)
    assert board["verdict"]["5"] == {"n": 1, "hit_rate": 1.0, "mean_followed_pct": 2.0, "mean_after_cost_pct": pytest.approx(1.67)}
    assert board["ai_call"]["5"]["hit_rate"] == 0.0 and board["broadcast_pick"]["5"]["n"] == 1
    assert board["shadow:rsi_reversal_5d"]["5"]["mean_followed_pct"] == -2.0
    assert scoreboard.calibration(records)["높음"]["n"] == 1


def test_weights_fall_back_to_the_ratio_then_follow_half_kelly():
    rules = REGISTRY["rules"]
    assert scoreboard.weights({"높음": {"n": 5}}, rules)["basis"] == "default_ratio"
    assert scoreboard.kelly_share(0.55, 1.0, 1.0) == pytest.approx(0.10)
    grades = {"높음": {"n": 40, "hit_rate": 0.60, "mean_win_pct": 2.0, "mean_loss_pct": 2.0},
              "보통": {"n": 40, "hit_rate": 0.55, "mean_win_pct": 2.0, "mean_loss_pct": 2.0},
              "낮음": {"n": 40, "hit_rate": 0.45, "mean_win_pct": 2.0, "mean_loss_pct": 2.0}}
    sized = scoreboard.weights(grades, rules)
    assert sized["share_of_capital"] == pytest.approx({"높음": 0.10, "보통": 0.05, "낮음": 0.0}) and sized["grades_in_order"]


def test_pages_cover_every_technique_and_the_rules(results, tmp_path):
    built = pages.build(REGISTRY, results, today="2026-12-12")
    assert set(built) == {"기법 목록.md", "공통 규칙.md"} | {f"기법/{t['name']}.md" for t in REGISTRY["techniques"].values()}
    assert "| [[기법/하루 5% 이상 급락]] | 오름 | 채택 | v1 |" in built["기법 목록.md"]
    assert "doc_type: report" in built["공통 규칙.md"] and "0.33%" in built["공통 규칙.md"] and "높음 3 : 보통 2 : 낮음 1" in built["공통 규칙.md"]
    written = pages.write(built, tmp_path)
    assert all(path.exists() and path.parts[-3:-1] != () for path in written) and (tmp_path / "멀린 테크놀로지" / "기법 목록.md").exists()


def test_indicators_match_the_shadow_rules(universe):
    rows = conditions.clean(universe["000004"])
    closes = rows["Close"].tolist()
    assert conditions.rsi(rows["Close"], 6).iloc[-1] == pytest.approx(shadow_rules.rsi(closes, 6)[-1])
    assert conditions.adx(rows, 14).iloc[-1] == pytest.approx(shadow_rules.adx(rows["High"].tolist(), rows["Low"].tolist(), closes, 14)[-1])


def test_one_yang_three_yin_fires_on_the_fifth_day_only():
    flat = [(100.0, 100.0)] * 30
    pattern = [(100.0, 104.0), (103.5, 102.5), (102.5, 101.5), (101.5, 101.0), (101.0, 105.0)]
    bars = flat + pattern + [(105.0, 105.0)] * 3
    frame = pd.DataFrame({"Open": [o for o, _ in bars], "Close": [c for _, c in bars],
                          "High": [max(o, c) for o, c in bars], "Low": [min(o, c) for o, c in bars],
                          "Volume": [1000.0] * len(bars)}, index=pd.bdate_range("2026-01-01", periods=len(bars)))
    fired = conditions.flags(frame, REGISTRY)["one_yang_three_yin"]
    assert fired.sum() == 1 and bool(fired.iloc[34])


def test_every_price_strategy_of_the_original_list_is_in_the_registry():
    from pathlib import Path

    originals = {path.stem for path in (Path(__file__).resolve().parents[1] / "strategies").glob("*.yaml")}
    covered = {technique["origin"] for technique in REGISTRY["techniques"].values() if technique.get("origin")}
    assert covered | set(REGISTRY["not_price_rules"]) == originals
    events = {name for name, technique in REGISTRY["techniques"].items() if not technique.get("cross_section")}
    assert events == set(conditions._FUNCTIONS)


def test_cross_sectional_techniques_pick_a_fifth_on_selection_days_without_looking_ahead(universe):
    panel = backtest.build_panel(universe, REGISTRY)
    picked = panel[panel["mom_12_1_top"]]
    days = pd.Series(sorted(panel["date"].unique()))
    month_ends = set(days.groupby([days.dt.year, days.dt.month]).max())
    assert len(picked) and set(picked["date"]) <= month_ends
    assert set(picked.groupby("date").size()) == {12}  # a fifth of 60 stocks
    one_day = picked["date"].iloc[-1]
    ranked = panel[panel["date"] == one_day].sort_values("mom_12_1", ascending=False)
    assert set(ranked["code"].head(12)) == set(picked[picked["date"] == one_day]["code"])
    assert set(panel[panel["reversal_1w_bottom"]]["date"]) <= set(days.groupby([days.dt.isocalendar().year, days.dt.isocalendar().week]).max())
    cut = {code: frame.iloc[:1000] for code, frame in universe.items()}
    early = backtest.build_panel(cut, REGISTRY)
    day = sorted(set(early[early["low_volatility"]]["date"]))[-2]  # not the cut's own last day: that one is a partial month
    assert set(early[(early["date"] == day) & early["low_volatility"]]["code"]) == \
        set(panel[(panel["date"] == day) & panel["low_volatility"]]["code"])


def test_a_planted_cross_sectional_effect_is_found():
    rng = np.random.default_rng(7)
    frames = {}
    for code in range(60):
        drift = (code % 5 - 2) * 0.0008  # some stocks keep rising, some keep falling: momentum by construction
        close = 10000.0 * np.cumprod(1.0 + rng.normal(drift, 0.015, len(DAYS)))
        open_ = np.concatenate([[10000.0], close[:-1]])
        frames[f"{code:06d}"] = pd.DataFrame({"Open": open_, "High": np.maximum(open_, close), "Low": np.minimum(open_, close),
                                              "Close": close, "Volume": 1000.0}, index=DAYS)
    found = backtest.run(frames, REGISTRY)["techniques"]
    assert found["mom_12_1_top"]["horizons"]["20"]["status"] == backtest.ADOPTED
    assert found["mom_12_1_bottom"]["horizons"]["20"]["status"] == backtest.ADOPTED
    assert found["reversal_1m_bottom"]["horizons"]["20"]["status"] != backtest.ADOPTED


def test_overseas_uses_only_the_us_session_before_the_korean_day_and_finds_a_planted_follow_through():
    from src.change_report.signal_lab import overseas

    rng = np.random.default_rng(11)
    us_days = pd.bdate_range("2019-01-01", periods=1500)
    us_close = 1000.0 * np.cumprod(1.0 + rng.normal(0.0, 0.02, len(us_days)))
    us = pd.DataFrame({"Close": us_close}, index=us_days)
    us_change = pd.Series(us_close, index=us_days).pct_change()
    kr_days = us_days[1:]  # each Korean day follows one US day
    previous_us = us_change.shift(0).reindex(us_days).iloc[:-1].values  # US change of the day before each Korean day
    intraday = 0.3 * np.nan_to_num(previous_us) + rng.normal(0.0, 0.01, len(kr_days))  # planted follow-through
    gap = 0.5 * np.nan_to_num(previous_us)
    open_, close, last = [], [], 10000.0
    for g, move in zip(gap, intraday):  # each open builds on the real previous close
        o = last * (1.0 + g)
        last = o * (1.0 + move)
        open_.append(o)
        close.append(last)
    stock = pd.DataFrame({"Open": open_, "Close": close}, index=kr_days)
    stock.iloc[300, stock.columns.get_loc("Open")] = 0.0  # a suspended day, as in Samsung's 2018 split
    night = overseas.us_overnight(us, kr_days)
    assert night.iloc[5] == pytest.approx(us_change.iloc[5] * 100.0)  # Korean day 5 = US day 6, sees US day 5
    found = overseas.study(stock, None, us, rules=REGISTRY["rules"])
    assert found["correlation"]["gap"]["all"] > 0.9 and found["correlation"]["open_1"]["all"] > 0.4
    up = found["events"]["us_up_big"]["horizons"]["1"]
    assert np.isfinite(up["mean_pct"]) and np.isfinite(up["t"])
    assert up["status"] == "adopted" and up["difference_pct"] > 0.5 and up["measure"] == "open_1"


def test_eras_places_today_on_the_internet_path_by_time_and_by_gain():
    from src.change_report.signal_lab import eras

    days = pd.bdate_range("1995-08-09", "2026-12-11")
    close = pd.Series(100.0, index=days)
    rise = days[(days >= "1995-08-09") & (days <= "2000-03-10")]
    close.loc[rise] = np.linspace(100.0, 600.0, len(rise))  # +500% to the planted peak
    fall = days[(days > "2000-03-10") & (days <= "2002-10-09")]
    close.loc[fall] = np.linspace(590.0, 150.0, len(fall))
    close.loc[days > "2002-10-09"] = 150.0
    ai = days[days >= "2022-11-30"]
    close.loc[ai] = np.linspace(150.0, 450.0, len(ai))  # +200% so far
    found = eras.compare({"test": close})["series"]["test"]
    assert found["internet"]["peak"] == "2000-03-10" and found["internet"]["gain_to_peak_pct"] == pytest.approx(500.0)
    assert found["internet"]["fall_after_peak_pct"] == pytest.approx(-75.0, abs=0.1)
    assert found["ai"]["gain_pct"] == pytest.approx(200.0)
    # +200% came 40% of the way up the internet rise (the planted rise is a straight line)
    assert found["analog"]["by_gain"]["sessions_in"] == pytest.approx(0.4 * found["internet"]["sessions_to_peak"], abs=2)
    assert found["analog"]["by_time"]["sessions_left_to_peak"] == found["internet"]["sessions_to_peak"] - found["ai"]["sessions"]


def test_regimes_find_an_edge_that_only_lives_in_the_ai_era_and_follow_it_without_hindsight():
    from src.change_report.signal_lab import regimes

    start = DAYS.get_indexer([pd.Timestamp("2022-11-30")], method="bfill")[0]
    frames = {}
    for code in range(1, 61):
        early, late = make_stock(code), make_stock(code, rebound=0.008)
        scale = early["Close"].iloc[start - 1] / late["Open"].iloc[start]
        frames[f"{code:06d}"] = pd.concat([early.iloc[:start], late.iloc[start:] * scale])
    index = make_stock(999)
    panel = backtest.build_panel(frames, REGISTRY)
    found = regimes.run(panel, REGISTRY, index)
    line = found["timeline"]["drop5_day"]["5"]
    assert line["2023H2"]["edge_pct"] > 0.5 and abs(line["2020H1"]["edge_pct"]) < 0.5
    assert found["states"]["ai_era"]["drop5_day"]["5"]["status"] == backtest.ADOPTED
    assert found["states"]["pre_ai"]["drop5_day"]["5"]["status"] != backtest.ADOPTED
    assert found["now"]["drop5_day"]["5"]["state"] in ("holding", "fading")
    groups = found["follow"]["5"]["groups"]
    assert groups["holding"]["cases"] > 0 and groups["holding"]["next_edge_pct"] > groups["not_alive"]["next_edge_pct"]


def test_fetch_falls_back_to_the_saved_universe_when_the_krx_listing_fails(tmp_path, monkeypatch):
    import importlib.util
    import json
    import sys
    import types

    spec = importlib.util.spec_from_file_location("merlin_signal_lab_cli", "scripts/merlin_signal_lab.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    fake = types.ModuleType("FinanceDataReader")

    def listing(_market):
        raise ValueError("Failed to load data from http://data.krx.co.kr/")

    fake.StockListing = listing
    fake.DataReader = lambda symbol, start, end: make_stock(int(symbol) if symbol.isdigit() else 7).iloc[:30]
    monkeypatch.setitem(sys.modules, "FinanceDataReader", fake)
    (tmp_path / "universe.json").write_text(json.dumps({"codes": ["000001", "000002"], "to": "2026-12-11"}))
    assert cli.fetch(tmp_path, 200, 1, []) == 0
    saved = json.loads((tmp_path / "universe.json").read_text())
    assert saved["codes"] == ["000001", "000002"] and "saved universe" in saved["basis"]
    assert (tmp_path / "prices" / "000002.csv").exists() and (tmp_path / "index.csv").exists()
    (tmp_path / "universe.json").unlink()
    assert cli.fetch(tmp_path, 200, 1, []) == 1  # nothing to fall back on
