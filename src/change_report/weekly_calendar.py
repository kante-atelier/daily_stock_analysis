# -*- coding: utf-8 -*-
"""Next week's schedule for the weekly edition. Dates only, no forecasts.

Three kinds of rows, each named with its source:

* computed from the exchange calendar: closed days, the futures/options expiry
  (second Thursday, moved to the session before when that day is closed);
* the customs office's usual release days for the 1st-10th and 1st-20th trade
  figures (the 11th and 21st, moved to the next working day);
* meeting dates published once a year (weekly_schedule.json).

Anything that is not collected yet is returned in ``missing`` so the page says
"not checked" instead of looking like an empty week.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .markets import MarketSpec
from .tracking import Profiles

SCHEDULE_PATH = Path(__file__).with_name("weekly_schedule.json")
WEEKDAYS_KO = "월화수목금토일"
ALL = "시장 전체"
NOT_COLLECTED = [
    "관심 종목의 실적 발표·기업설명회·주주총회 일정: 아직 자동으로 모으지 않습니다.",
    "미국 물가·고용 같은 경제지표 발표 일정: 아직 자동으로 모으지 않습니다.",
]


def day_label(day: date) -> str:
    return f"{day.day}({WEEKDAYS_KO[day.weekday()]})"


def _working_day_on_or_after(spec: MarketSpec, day: date) -> date:
    while not spec.is_session(day):
        day += timedelta(days=1)
    return day


def expiry_day(spec: MarketSpec, year: int, month: int) -> date:
    """Second Thursday of the month, or the session before it when the exchange is closed that day."""
    first = date(year, month, 1)
    day = first + timedelta(days=(3 - first.weekday()) % 7 + 7)
    return day if spec.is_session(day) else spec.previous_session(day)


def customs_days(spec: MarketSpec, year: int, month: int) -> Dict[date, str]:
    return {
        _working_day_on_or_after(spec, date(year, month, 11)): f"관세청 {month}월 1~10일 수출입 속보",
        _working_day_on_or_after(spec, date(year, month, 21)): f"관세청 {month}월 1~20일 수출입 속보",
    }


def collect(
    spec: MarketSpec, week: List[date], profiles: Profiles, schedule_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Rows for the days in ``week`` (Monday to Friday of next week), in date order."""
    rows: List[Dict[str, Any]] = []
    missing = list(NOT_COLLECTED)
    customs_names = [security.name for security in spec.securities if profiles.get(security.code).customs]
    months = sorted({(day.year, day.month) for day in week})

    for day in week:
        if not spec.is_session(day):
            rows.append(
                {"date": day, "event": f"{spec.name} 증시 휴장", "related": ALL, "source": "거래소 달력", "key": True}
            )
    for year, month in months:
        expiry = expiry_day(spec, year, month)
        if expiry in week:
            quad = "선물·옵션 동시 만기일" if month % 3 == 0 else "옵션 만기일"
            rows.append(
                {"date": expiry, "event": quad, "related": ALL, "source": "거래소 규정(둘째 목요일)", "key": False}
            )
        for day, name in customs_days(spec, year, month).items():
            if day in week:
                rows.append(
                    {
                        "date": day,
                        "event": name,
                        "related": ", ".join(customs_names) or ALL,
                        "source": "관세청(통상 발표일)",
                        "key": bool(customs_names),
                    }
                )

    try:
        schedule = json.loads(Path(schedule_path or SCHEDULE_PATH).read_text(encoding="utf-8")).get("events") or []
    except (OSError, json.JSONDecodeError):
        schedule = []
        missing.append("연간 회의 일정표를 읽지 못했습니다.")
    for item in schedule:
        dates = [date.fromisoformat(text) for text in item.get("dates") or []]
        for day in dates:
            if day in week:
                rows.append({"date": day, "event": item["name"], "related": ALL, "source": item["source"], "key": True})
        if not any(day >= week[0] for day in dates):
            # The file has run out: say so instead of showing a week with no meeting.
            missing.append(f"{item['source']} 회의 일정: 일정표에 이번 주 이후 날짜가 없어 확인하지 못했습니다.")

    rows.sort(key=lambda row: row["date"])
    return {
        "calendar": [
            {
                "day": day_label(row["date"]),
                "event": row["event"],
                "related": row["related"],
                "source": row["source"],
                "key": row["key"],
            }
            for row in rows
        ],
        "missing": missing,
    }
