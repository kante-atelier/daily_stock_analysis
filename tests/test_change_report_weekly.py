# -*- coding: utf-8 -*-
"""Offline tests for the weekly edition (src/change_report/weekly.py)."""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd

from src.change_report import weekly, weekly_calendar
from src.change_report.models import market_key
from src.change_report.stocknote.weekly import render_weekly_html
from src.change_report.settings import Settings
from src.change_report.store import Store
from src.change_report.tracking import Profiles, StockProfile
from tests.test_change_report import KST, SAMSUNG, RecordingPost, fake_spec, run_once

SUNDAY = date(2026, 12, 13)
WEEK = [date(2026, 12, day) for day in (7, 8, 9, 10, 11)]


def frame(closes, last="2026-12-11"):
    days = pd.bdate_range(end=last, periods=len(closes))
    return pd.DataFrame({"Open": closes, "Close": closes}, index=days)


def verdict(day, verdict_text, previous="", start="", new_sample=True, cards=(), invalidation=()):
    return {
        "type": "verdict",
        "security": SAMSUNG.key,
        "name": SAMSUNG.name,
        "trade_date": day,
        "sent_verdict": {"verdict": verdict_text},
        "scoring": {"start_session": start, "new_sample": new_sample},
        "analysis": {
            "previous_verdict": previous,
            "hypotheses": [{"text": "수출이 늘었습니다[E1].", "ok": True}],
            "invalidation": [{"text": line, "ok": True} for line in invalidation],
        },
        "cards": list(cards),
    }


def test_closed_day_plan_picks_the_last_day_of_a_closure():
    spec = fake_spec()
    assert weekly.closed_day_plan(spec, date(2026, 12, 12)) == ""  # Saturday: the weekend is not over
    assert weekly.closed_day_plan(spec, SUNDAY) == weekly.WEEKLY
    assert weekly.closed_day_plan(spec, date(2026, 12, 14)) == ""  # a session
    assert weekly.closed_day_plan(spec, date(2026, 12, 25)) == ""  # Friday holiday: the closure runs to Sunday
    assert weekly.closed_day_plan(spec, date(2026, 12, 27)) == weekly.WEEKLY
    assert weekly.closed_day_plan(spec, date(2027, 3, 1)) == weekly.WEEKLY  # Monday holiday ends a 3-day closure
    assert weekly.closed_day_plan(spec, date(2027, 5, 5)) == weekly.NOTICE  # a single closed Wednesday
    assert weekly.review_sessions(spec, SUNDAY) == WEEK
    assert weekly.next_week_days(spec, SUNDAY)[0] == date(2026, 12, 14)
    assert "5월 6일(목)" in weekly.notice_text(spec, date(2027, 5, 5))
    # Week names follow the Thursday, so this week and the next never share one.
    assert [weekly._week_of_month(date(2026, 12, day)) for day in (4, 11, 14)] == [
        "12월 첫째 주",
        "12월 둘째 주",
        "12월 셋째 주",
    ]
    assert weekly._week_of_month(date(2026, 11, 30)) == "12월 첫째 주"


def test_calendar_rows_come_from_rules_and_the_yearly_file():
    spec = fake_spec()
    profiles = Profiles({SAMSUNG.code: StockProfile(code=SAMSUNG.code, customs=[{"hs": "854232"}])})
    january = weekly_calendar.collect(spec, [date(2027, 1, day) for day in (11, 12, 13, 14, 15)], profiles)
    events = [(row["day"], row["event"], row["key"]) for row in january["calendar"]]
    assert ("11(월)", "관세청 1월 1~10일 수출입 속보", True) in events
    assert ("14(목)", "옵션 만기일", False) in events
    assert ("14(목)", "한국은행 금융통화위원회 기준금리 결정", True) in events
    assert january["calendar"][0]["related"] == SAMSUNG.name
    # The 21st on a Saturday moves to Monday; a closed weekday is listed; uncollected items are named, not hidden.
    assert weekly_calendar._working_day_on_or_after(spec, date(2027, 8, 21)) == date(2027, 8, 23)
    christmas = weekly_calendar.collect(spec, [date(2026, 12, day) for day in (21, 22, 23, 24, 25)], profiles)
    assert christmas["calendar"][-1]["event"] == "테스트 증시 휴장"
    assert any("실적 발표" in line for line in christmas["missing"])
    assert weekly_calendar.expiry_day(spec, 2026, 12) == date(2026, 12, 10)


def test_weekly_note_reads_the_week_back_from_the_log():
    spec = fake_spec()
    # 30 sessions ending Friday 12-11: flat at 100, then the stock gains 1 a day this week while the index stays flat.
    stock = frame([100.0] * 25 + [101.0, 102.0, 103.0, 104.0, 105.0])
    index = frame([100.0] * 30)
    filing = {"kind": "event", "is_new": True, "label": "공시(공급계약)", "text": "단일판매ㆍ공급계약체결"}
    records = [
        verdict("2026-12-01", "상승", start="2026-12-02"),  # 5 sessions end 12-08: scored this week, a hit
        verdict("2026-12-02", "하락", start="2026-12-03"),  # ends 12-09: a miss
        verdict("2026-12-03", "상승", start="2026-12-04", new_sample=False),  # carried over: not a new sample
        verdict("2026-12-07", "중립", previous="중립", start="2026-12-08"),
        verdict("2026-12-09", "상승", previous="중립", start="2026-12-10", cards=[filing]),
        verdict(
            "2026-12-11", "상승", previous="상승", start="2026-12-14", invalidation=["거래량이 줄면[E2] 버립니다."]
        ),
        {"type": "common_risk", "trade_date": "2026-12-11", "common_risk": "같은 통계 하나에 기댑니다."},
    ]
    picks = [
        {"date": "2026-11-12", "kind": "stock", "code": SAMSUNG.code, "name": "삼성전자", "program": "클로징벨 라이브"},
        {"date": "2026-12-10", "kind": "stock", "code": "042660", "name": "한화오션", "program": "마켓 브리핑"},
    ]
    frames = {SAMSUNG.key: stock, market_key("KR"): index}
    note = weekly.build_weekly_note(
        spec, records, frames, picks, SUNDAY, datetime(2026, 12, 13, 20, 30, tzinfo=KST), profiles=Profiles()
    )

    row = note["review"]["stocks"][0]
    assert round(row["week_return"], 2) == 5.0 and round(row["vs_index"], 2) == 5.0
    assert (row["verdict_start"], row["verdict_end"], row["headline"]) == ("중립", "상승", "판정 바뀜")
    assert {"day": "수", "mark": "판정 바뀜", "text": "중립에서 상승으로 바뀌었습니다. 수출이 늘었습니다."} in row[
        "diary"
    ]
    assert any(line["text"].startswith("공시(공급계약)") for line in row["diary"])
    assert note["review"]["index"]["week_return"] == 0.0 and note["report_id"] == "KR-2026-W50-WEEKLY-V1"

    score = note["scorecard"]
    assert [(item["date"], item["verdict"], item["result"]) for item in score["rows"]] == [
        ("12.01", "상승", "맞음"),
        ("12.02", "하락", "틀림"),
    ]
    assert (score["total"], score["hits"]) == (2, 1)
    picked = note["broadcast_scorecard"]
    assert [item["name"] for item in picked["rows"]] == ["삼성전자"] and picked["rows"][0]["who"] == "클로징벨 라이브"
    assert picked["this_week"] == ["한화오션(마켓 브리핑, 12.10)"]

    assert note["joker"] == "같은 통계 하나에 기댑니다."
    assert note["preview"]["stocks"][0]["watch"] == ["거래량이 줄면 버립니다."]
    assert note["preview"]["label"].endswith("(12.14~12.18)") and "lock" not in note
    html = render_weekly_html(note)
    assert "선장님" in html and "판정 바뀜" in html and "한화오션(마켓 브리핑, 12.10)" in html


def test_missing_prices_are_reported_not_guessed():
    note = weekly.build_weekly_note(
        fake_spec(), [], {}, [], SUNDAY, datetime(2026, 12, 13, 20, 30, tzinfo=KST), profiles=Profiles()
    )
    row = note["review"]["stocks"][0]
    assert row["week_return"] is None and row["verdict_end"] == "기록 없음" and row["diary"] == []
    assert "코스피 시세를 받지 못했습니다." in note["problems"] and note["scorecard"]["rows"] == []
    assert "시세를 다 받지 못해" in note["letter"][0]
    assert "아직 채점이 끝난 판정이 없습니다" in render_weekly_html(note)


def test_sunday_run_sends_the_weekly_edition_once(tmp_path, monkeypatch):
    monkeypatch.setattr(weekly, "html_to_pdf", lambda html_text, out_path: None)  # no browser in tests: text goes out
    post = RecordingPost()
    saturday = run_once(tmp_path, post, now=datetime(2026, 12, 12, 20, 40, tzinfo=KST))
    assert (saturday.status, saturday.reason) == ("skipped", "휴장일") and post.payloads == []
    timed = Settings(
        data_dir=tmp_path,
        telegram_bot_token="t",
        telegram_chat_id="42",
        joker_backend="off",
        hermes_enabled=False,
        send_time="20:30",
    )
    early = run_once(tmp_path, post, now=datetime(2026, 12, 13, 9, 0, tzinfo=KST), settings=timed)
    assert (early.status, early.reason) == ("skipped", "휴장일(발송 시각 전)") and post.payloads == []

    sent = run_once(tmp_path, post, now=datetime(2026, 12, 13, 20, 40, tzinfo=KST))
    assert (sent.status, sent.reason, sent.delivery_format) == ("sent", "주간호", "text")
    assert "여의도 수첩 주간호" in post.payloads[0]["text"] and len(post.payloads) == 1
    records = list(Store(tmp_path).iter_records())
    assert [record["type"] for record in records] == ["weekly_delivery"] and records[0]["ok"] is True
    assert (tmp_path / "notes" / "KR-2026-W50-WEEKLY-V1.html").exists()

    again = run_once(tmp_path, post, now=datetime(2026, 12, 13, 21, 30, tzinfo=KST))
    assert (again.status, again.reason) == ("skipped", "주간호 이미 발송함") and len(post.payloads) == 1


def test_forced_run_before_the_close_reviews_up_to_the_last_finished_session(tmp_path):
    friday_morning = run_once(
        tmp_path, RecordingPost(), now=datetime(2026, 12, 11, 8, 0, tzinfo=KST), dry_run=True, weekly=True
    )
    assert friday_morning.note["trade_date"] == "2026-12-10" and friday_morning.note["week_label"].endswith(
        "(12.7~12.10)"
    )
    assert any(line.startswith("⚠️") for line in friday_morning.messages[0].splitlines())  # fake spec has no price rows


def test_single_closed_weekday_gets_one_notice_and_dry_run_sends_nothing(tmp_path):
    post = RecordingPost()
    preview = run_once(tmp_path, post, now=datetime(2026, 12, 13, 20, 40, tzinfo=KST), dry_run=True)
    assert (
        preview.status == "preview" and preview.note["kind"] == "weekly" and preview.note_html and post.payloads == []
    )
    assert not (tmp_path / "notes").exists()

    holiday = datetime(2027, 5, 5, 20, 40, tzinfo=KST)
    assert run_once(tmp_path, post, now=holiday).reason == "휴장 알림"
    assert "휴장일이라 여의도 수첩을 쉽니다" in post.payloads[0]["text"]
    assert run_once(tmp_path, post, now=holiday).reason == "휴장 알림 이미 보냄" and len(post.payloads) == 1
