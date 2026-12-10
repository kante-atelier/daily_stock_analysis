# -*- coding: utf-8 -*-
"""Weekly edition (주간호): what is sent on the last closed day before the market reopens.

Part 1 reads the week back from what is already on file (the verdict log, the
price history, the broadcast pick ledger). Part 2 lists next week's schedule
and, per stock, the conditions under which Friday's verdict would be dropped.
No verdict is made here and no AI is called: every line is assembled by code
from stored records, so the weekly edition cannot change or re-read a verdict.

A single closed weekday gets a one-line notice instead.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd

from . import weekly_calendar
from .markets import MarketSpec
from .models import EvidenceCard, Security, Topic, market_key
from .formatting import format_value
from .providers.base import RunContext
from .report import DISCLAIMER
from .scoring import score_window
from .stocknote.pdf import html_to_pdf
from .stocknote.weekly import WEEKLY_TITLE, render_weekly_html
from .tracking import Profiles, load_profiles

logger = logging.getLogger(__name__)

WEEKLY, NOTICE = "weekly", "notice"
SESSION_SETTLE = time(15, 45)  # same as the daily report: before this a session has no close
VERDICT_HORIZON = 5
PICK_HORIZON = 20
BIG_MOVE_PCT = 3.0
UP, DOWN, HOLD = "상승", "하락", "보류"
_REF_RE = re.compile(r"\[E\d+\]")
_CARD_FIELDS = set(EvidenceCard.__dataclass_fields__)


# -- which day gets what -------------------------------------------------------
def closed_day_plan(spec: MarketSpec, today: date) -> str:
    """The weekly edition on the last day of a closure of two days or more, a notice on a single closed day."""
    if spec.is_session(today) or not spec.is_session(today + timedelta(days=1)):
        return ""
    return WEEKLY if not spec.is_session(today - timedelta(days=1)) else NOTICE


def review_sessions(spec: MarketSpec, today: date) -> List[date]:
    """The sessions of the calendar week that holds the last finished session."""
    last = spec.last_session_on_or_before(today)
    sessions = [last]
    while True:
        previous = spec.previous_session(sessions[0])
        if previous.isocalendar()[:2] != last.isocalendar()[:2]:
            return sessions
        sessions.insert(0, previous)


def session_after(spec: MarketSpec, day: date) -> date:
    """The first session after ``day``, which may itself be a closed day."""
    day += timedelta(days=1)
    while not spec.is_session(day):
        day += timedelta(days=1)
    return day


def next_week_days(spec: MarketSpec, today: date) -> List[date]:
    """Monday to Friday of the week in which the market reopens."""
    reopen = session_after(spec, today)
    monday = reopen - timedelta(days=reopen.weekday())
    return [monday + timedelta(days=offset) for offset in range(5)]


def weekly_report_id(spec: MarketSpec, sessions: List[date]) -> str:
    year, week, _ = sessions[-1].isocalendar()
    return f"{spec.code}-{year}-W{week:02d}-WEEKLY-V1"


# -- prices --------------------------------------------------------------------
def load_frames(spec: MarketSpec, last_session: date, now: datetime, extra: Iterable[Security] = ()) -> Dict[str, Any]:
    """Price history up to the last session for the index, the watchlist and ``extra`` (broadcast picks)."""
    ctx = RunContext(
        market=spec.code,
        trade_date=last_session,
        prev_trade_date=spec.previous_session(last_session),
        cutoff=now,
        collected_at=now.isoformat(timespec="seconds"),
        state={},
    )
    frames: Dict[str, Any] = ctx.state.setdefault("_frames", {})
    wanted: List[Tuple[Topic, Optional[Security], str]] = [(Topic.INDEX, None, market_key(spec.code))]
    wanted += [(Topic.PRICE, security, security.key) for security in list(spec.securities) + list(extra)]
    for topic, security, owner in wanted:
        for provider in spec.providers_for(topic):
            if owner in frames:
                break
            try:
                provider.fetch(topic, security, ctx)
            except Exception as exc:  # one source failing must not stop the edition
                logger.warning("Weekly price fetch failed for %s via %s: %s", owner, provider.name, type(exc).__name__)
    return frames


def _closes(frame: Any) -> Optional[pd.Series]:
    if frame is None or not len(frame) or "Close" not in getattr(frame, "columns", []):
        return None
    return frame[frame["Close"].notna()].sort_index()["Close"]


def period_return(frame: Any, first: date, last: date) -> Optional[float]:
    """Percent change from the close before ``first`` to the close of ``last``. None when either is absent."""
    closes = _closes(frame)
    if closes is None:
        return None
    before = closes[closes.index < pd.Timestamp(first)]
    upto = closes[closes.index <= pd.Timestamp(last)]
    if not len(before) or not len(upto) or upto.index[-1].date() != last or before.iloc[-1] <= 0:
        return None
    return (float(upto.iloc[-1]) / float(before.iloc[-1]) - 1.0) * 100.0


def _path(frame: Any, first: date, days: List[date]) -> Optional[List[float]]:
    values = [period_return(frame, first, day) for day in days]
    return None if any(value is None for value in values) else [0.0] + values


# -- reading the log -----------------------------------------------------------
def _plain(text: str) -> str:
    return _REF_RE.sub("", text or "").strip()


def _latest_verdicts(records: Iterable[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """(security, trade_date) -> the last verdict record logged for that day."""
    rows: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for record in records:
        if record.get("type") == "verdict":
            rows[(record["security"], record["trade_date"])] = record
    return rows


def _verdict_of(record: Optional[Dict[str, Any]]) -> str:
    return (record or {}).get("sent_verdict", {}).get("verdict", "")


def _card_value(raw: Dict[str, Any]) -> str:
    return format_value(EvidenceCard(**{key: value for key, value in raw.items() if key in _CARD_FIELDS}))


def _diary(security: Security, sessions: List[date], verdicts, frame: Any, spec: MarketSpec) -> List[Dict[str, str]]:
    lines: List[Dict[str, str]] = []
    for day in sessions:
        label = weekly_calendar.WEEKDAYS_KO[day.weekday()]
        record = verdicts.get((security.key, day.isoformat()))
        if record is None:
            lines.append({"day": label, "text": "이날 수첩 기록이 없습니다."})
            continue
        analysis = record.get("analysis") or {}
        now_verdict, before = _verdict_of(record), analysis.get("previous_verdict", "")
        if before and now_verdict and before != now_verdict:
            reason = next(
                (_plain(item.get("text", "")) for item in analysis.get("hypotheses") or [] if item.get("ok", True)), ""
            )
            mark = "보류 해제" if before == HOLD else "보류" if now_verdict == HOLD else "판정 바뀜"
            lines.append(
                {
                    "day": label,
                    "mark": mark,
                    "text": f"{before}에서 {now_verdict}으로 바뀌었습니다." + (f" {reason}" if reason else ""),
                }
            )
        for card in record.get("cards") or []:
            if card.get("kind") == "event" and card.get("is_new"):
                lines.append({"day": label, "text": f"{card.get('label', '공시')}: {card.get('text', '')}"})
        move = period_return(frame, day, day)
        if move is not None and abs(move) >= BIG_MOVE_PCT:
            lines.append({"day": label, "text": f"주가 {move:+.1f}%"})
    return lines


def _monthly(sessions: List[date], verdicts, securities: List[Security]) -> List[str]:
    """Monthly statistics first seen this week, one line per series with the stocks it belongs to."""
    seen: Dict[str, Dict[str, Any]] = {}
    for security in securities:
        for day in sessions:
            record = verdicts.get((security.key, day.isoformat())) or {}
            for card in record.get("cards") or []:
                if (
                    card.get("topic") == Topic.SECTOR.value
                    and card.get("is_new")
                    and card.get("category") == "월간 통계"
                ):
                    entry = seen.setdefault(card["metric"], {"card": card, "day": day, "names": []})
                    if security.name not in entry["names"]:
                        entry["names"].append(security.name)
    lines = []
    for entry in seen.values():
        card = entry["card"]
        period = f" {card['period']}" if card.get("period") else ""
        lines.append(
            f"{card['label']}{period}: {_card_value(card)} · {card['source']} · "
            f"{weekly_calendar.WEEKDAYS_KO[entry['day'].weekday()]}요일 처음 확인 · {', '.join(entry['names'])}"
        )
    return lines


# -- scorecards ----------------------------------------------------------------
def score_verdicts(
    records: Iterable[Dict[str, Any]], frames: Dict[str, Any], index_key: str, sessions: List[date]
) -> Dict[str, Any]:
    """Finished 5-session windows of 상승/하락 verdicts: this week's rows and the running count."""
    rows, total, hits = [], 0, 0
    for record in _latest_verdicts(records).values():
        scoring = record.get("scoring") or {}
        verdict = _verdict_of(record)
        if verdict not in (UP, DOWN) or not scoring.get("new_sample") or not scoring.get("start_session"):
            continue
        result = score_window(
            frames.get(record["security"]),
            frames.get(index_key),
            date.fromisoformat(scoring["start_session"]),
            VERDICT_HORIZON,
        )
        if result["status"] != "scored" or date.fromisoformat(result["end_session"]) > sessions[-1]:
            continue
        hit = result["beat_index"] if verdict == UP else not result["beat_index"]
        total, hits = total + 1, hits + int(hit)
        if date.fromisoformat(result["end_session"]) >= sessions[0]:
            rows.append(
                {
                    "date": record["trade_date"][5:].replace("-", "."),
                    "name": record["name"],
                    "verdict": verdict,
                    "stock_return": result["stock_return_pct"],
                    "index_return": result["index_return_pct"],
                    "result": "맞음" if hit else "틀림",
                    "_sort": record["trade_date"],
                }
            )
    rows.sort(key=lambda row: (row.pop("_sort"), row["name"]))
    week_hits = sum(row["result"] == "맞음" for row in rows)
    if rows:
        summary = (
            f"이번 주에 {VERDICT_HORIZON}거래일 채점이 끝난 판정은 {len(rows)}건이고 그중 {week_hits}건이 맞았습니다. "
            f"지금까지 누적은 {total}건 가운데 {hits}건입니다."
        )
    elif total:
        summary = f"이번 주에 새로 채점이 끝난 판정은 없습니다. 지금까지 누적은 {total}건 가운데 {hits}건입니다."
    else:
        summary = f"아직 채점이 끝난 판정이 없습니다. 판정한 뒤 {VERDICT_HORIZON}거래일이 지나야 채점됩니다."
    return {
        "summary": summary,
        "rows": rows,
        "total": total,
        "hits": hits,
        "method": f"맞음은 판정을 보낸 다음 거래일 시가부터 {VERDICT_HORIZON}거래일째 종가까지 종목 수익률이 코스피 수익률보다 "
        "높았는지(상승 판정) 또는 낮았는지(하락 판정)로 정합니다. 새로 내린 판정만 세고, 중립과 보류는 맞고 틀림을 "
        "따지지 않습니다. 건수가 30건이 되기 전에는 실력으로 읽기 어렵습니다.",
    }


def load_picks(data_dir: Path) -> List[Dict[str, Any]]:
    try:
        rows = json.loads((Path(data_dir) / "broadcast" / "picks.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def pick_securities(spec: MarketSpec, picks: List[Dict[str, Any]]) -> List[Security]:
    """Stocks the broadcasts named that are not on the watchlist: their prices are needed for scoring."""
    known = {security.code for security in spec.securities}
    extra: Dict[str, Security] = {}
    for pick in picks:
        code = pick.get("code") or ""
        if pick.get("kind") == "stock" and code and code not in known:
            extra.setdefault(code, Security(market=spec.code, code=code, name=pick.get("name", code)))
    return list(extra.values())


def score_picks(
    spec: MarketSpec, picks: List[Dict[str, Any]], frames: Dict[str, Any], sessions: List[date]
) -> Dict[str, Any]:
    """Broadcast picks whose 20-session window closed this week. Before any has, this week's picks are listed unscored."""
    rows, seen = [], set()
    for pick in sorted(picks, key=lambda item: item.get("date", "")):
        code, day = pick.get("code") or "", pick.get("date") or ""
        if pick.get("kind") != "stock" or not code or not day or (code, day, pick.get("program")) in seen:
            continue
        seen.add((code, day, pick.get("program")))
        start = session_after(spec, date.fromisoformat(day))
        result = score_window(
            frames.get(Security(market=spec.code, code=code, name="").key),
            frames.get(market_key(spec.code)),
            start,
            PICK_HORIZON,
        )
        if result["status"] != "scored" or not sessions[0] <= date.fromisoformat(result["end_session"]) <= sessions[-1]:
            continue
        rows.append(
            {
                "date": day[5:].replace("-", "."),
                "name": pick.get("name", ""),
                "who": pick.get("program", ""),
                "stock_return": result["stock_return_pct"],
                "vs_index": result["excess_pct_point"],
            }
        )
    week = [pick for pick in picks if sessions[0].isoformat() <= (pick.get("date") or "") <= sessions[-1].isoformat()]
    named = []
    for pick in week:
        text = f"{pick.get('name', '')}({pick.get('program', '')}, {pick['date'][5:].replace('-', '.')})"
        if text not in named:
            named.append(text)
    if rows:
        beat = sum(row["vs_index"] > 0 for row in rows)
        summary = f"방송이 꼽은 종목 가운데 이번 주에 {PICK_HORIZON}거래일이 지난 것은 {len(rows)}개이고, 그중 {beat}개가 코스피보다 더 올랐습니다."
    else:
        summary = f"방송이 꼽은 뒤 {PICK_HORIZON}거래일이 지난 종목이 아직 없습니다."
    return {
        "summary": summary,
        "rows": rows,
        "this_week": named,
        "method": f"언급한 다음 거래일 시가부터 {PICK_HORIZON}거래일째 종가까지의 수익률입니다. 방송 의견을 채점한 것이며 "
        "멀린 판정과는 따로 셉니다.",
    }


# -- the note ------------------------------------------------------------------
def _week_of_month(day: date) -> str:
    """ "12월 둘째 주": a week belongs to the month its Thursday falls in, so two weeks in a row never share a name."""
    thursday = day + timedelta(days=3 - day.weekday())
    return f"{thursday.month}월 {'첫째 둘째 셋째 넷째 다섯째'.split()[(thursday.day - 1) // 7]} 주"


def _span(days: List[date]) -> str:
    return f"{days[0].month}.{days[0].day}~{days[-1].month}.{days[-1].day}"


def _letter(stocks: List[Dict[str, Any]], index_return: Optional[float], calendar: List[Dict[str, Any]]) -> List[str]:
    """A short opening made of facts already in the tables. Written by code, not by AI."""
    lines = []
    ranked = sorted((item for item in stocks if item["vs_index"] is not None), key=lambda item: item["vs_index"])
    if index_return is not None and ranked:
        best, worst = ranked[-1], ranked[0]
        text = f"선장님, 지난주 코스피는 {index_return:+.1f}% 움직였습니다. "
        if best is worst:
            text += f"{best['name']}의 코스피 대비 성적은 {best['vs_index']:+.1f}%p입니다."
        else:
            text += (
                f"코스피와 견주어 가장 앞선 종목은 {best['name']}({best['vs_index']:+.1f}%p), "
                f"가장 뒤처진 종목은 {worst['name']}({worst['vs_index']:+.1f}%p)입니다."
            )
        lines.append(text)
    else:
        lines.append("선장님, 지난주 시세를 다 받지 못해 등락 비교는 비워 두었습니다.")
    flipped = [
        item["name"] for item in stocks if item["verdict_start"] and item["verdict_start"] != item["verdict_end"]
    ]
    lines.append(
        f"한 주 사이 판정이 달라진 종목은 {', '.join(flipped)}입니다."
        if flipped
        else "한 주 동안 판정이 달라진 종목은 없습니다."
    )
    keys = [row for row in calendar if row.get("key")]
    if keys:
        lines.append(
            "다음 주에 먼저 볼 일정은 " + ", ".join(f"{row['day']} {row['event']}" for row in keys[:2]) + "입니다."
        )
    return lines


def build_weekly_note(
    spec: MarketSpec,
    records: List[Dict[str, Any]],
    frames: Dict[str, Any],
    picks: List[Dict[str, Any]],
    today: date,
    now: datetime,
    profiles: Optional[Profiles] = None,
    review_until: Optional[date] = None,
) -> Dict[str, Any]:
    sessions = review_sessions(spec, review_until or today)
    first, last = sessions[0], sessions[-1]
    before = spec.previous_session(first)
    index_key = market_key(spec.code)
    verdicts = _latest_verdicts(records)
    problems: List[str] = []

    index_frame = frames.get(index_key)
    index_return = period_return(index_frame, first, last)
    index_closes = _closes(index_frame)
    week_closes = (
        None
        if index_closes is None
        else index_closes[(index_closes.index >= pd.Timestamp(first)) & (index_closes.index <= pd.Timestamp(last))]
    )
    if index_return is None:
        problems.append("코스피 시세를 받지 못했습니다.")

    stocks = []
    for security in spec.securities:
        frame = frames.get(security.key)
        week_return = period_return(frame, first, last)
        if week_return is None:
            problems.append(f"{security.name} 시세를 받지 못했습니다.")
        day_records = [verdicts.get((security.key, day.isoformat())) for day in sessions]
        on_file = [record for record in day_records if record]
        start, end = _verdict_of(on_file[0]) if on_file else "", _verdict_of(on_file[-1]) if on_file else ""
        diary = _diary(security, sessions, verdicts, frame, spec)
        marks = [line["mark"] for line in diary if line.get("mark")]
        headline = (
            ", ".join(dict.fromkeys(marks))
            if marks
            else (
                "수첩 기록 없음"
                if not on_file
                else f"한 주 내내 {end} 판정" if len(on_file) == len(sessions) else f"{end} 판정 유지"
            )
        )
        stocks.append(
            {
                "name": security.name,
                "key": security.key,
                "week_return": week_return,
                "vs_index": None if week_return is None or index_return is None else week_return - index_return,
                "verdict_start": start or "기록 없음",
                "verdict_end": end or "기록 없음",
                "headline": headline,
                "diary": (
                    [line for line in diary if line.get("mark") or "기록이 없습니다" not in line["text"]]
                    if on_file
                    else []
                ),
                "last_record": on_file[-1] if on_file else None,
            }
        )

    chart = None
    index_path = _path(index_frame, first, sessions)
    ranked = sorted((item for item in stocks if item["vs_index"] is not None), key=lambda item: item["vs_index"])
    if index_path and ranked:
        series = [{"name": "코스피", "values": index_path, "dashed": True}]
        for entry in ([ranked[-1]] if ranked[-1] is ranked[0] else [ranked[-1], ranked[0]]):
            path = _path(frames.get(entry["key"]), first, sessions)
            if path:
                series.append({"name": entry["name"], "values": path})
        chart = {
            "title": "한 주 흐름(전주 마지막 종가 = 0%) · 코스피와 가장 앞선·뒤처진 종목",
            "source": "KRX 시세",
            "unit": "%",
            "x": [before.isoformat()] + [day.isoformat() for day in sessions],
            "series": series,
        }

    next_days = next_week_days(spec, today)
    schedule = weekly_calendar.collect(spec, next_days, profiles or load_profiles())
    common = next(
        (
            record
            for record in reversed(records)
            if record.get("type") == "common_risk"
            and first.isoformat() <= record.get("trade_date", "") <= last.isoformat()
        ),
        None,
    )

    watch = []
    for item in stocks:
        analysis = (item["last_record"] or {}).get("analysis") or {}
        lines = [_plain(entry.get("text", "")) for entry in analysis.get("invalidation") or [] if entry.get("ok", True)]
        related = [f"{row['day']} {row['event']}" for row in schedule["calendar"] if item["name"] in row["related"]]
        watch.append(
            {
                "name": item["name"],
                "verdict": item["verdict_end"],
                "watch": [f"일정: {text}" for text in related] + [line for line in lines if line]
                or ["금요일 수첩에 적어 둔 확인 조건이 없습니다."],
            }
        )

    for item in stocks:
        item.pop("last_record")
        item.pop("key")
    return {
        "kind": "weekly",
        "title": WEEKLY_TITLE,
        "report_id": weekly_report_id(spec, sessions),
        "trade_date": last.isoformat(),
        "weekday": weekly_calendar.WEEKDAYS_KO[last.weekday()],
        "week_label": f"{_week_of_month(last)} ({_span(sessions)})",
        "sent_label": f"{today.isoformat()}({weekly_calendar.WEEKDAYS_KO[today.weekday()]}) 발송 · 정보 마감 {now.strftime('%H:%M')}",
        "letter": _letter(stocks, index_return, schedule["calendar"]),
        "review": {
            "index": {
                "name": "코스피",
                "week_return": index_return,
                "close": "" if week_closes is None or not len(week_closes) else f"{float(week_closes.iloc[-1]):,.2f}",
                "range": (
                    ""
                    if week_closes is None or not len(week_closes)
                    else f"종가 기준 주중 최저 {float(week_closes.min()):,.0f} · 최고 {float(week_closes.max()):,.0f}"
                ),
            },
            "chart": chart,
            "stocks": stocks,
        },
        "scorecard": score_verdicts(records, frames, index_key, sessions),
        "broadcast_scorecard": score_picks(spec, picks, frames, sessions),
        "monthly": _monthly(sessions, verdicts, list(spec.securities)),
        "joker": (common or {}).get("common_risk", ""),
        "preview": {
            "label": f"{_week_of_month(next_days[0])} ({_span(next_days)})",
            "calendar": schedule["calendar"],
            "missing": schedule["missing"],
            "stocks": watch,
        },
        "problems": problems,
        "sources": [
            "시세: KRX(종목은 넥스트레이드 포함 종가)",
            "판정·공시·월간 통계: 평일 여의도 수첩에 기록된 내용",
            "일정: 거래소 달력, 관세청 통상 발표일, 미국 연준·한국은행 연간 회의 일정",
        ],
        "disclaimer": DISCLAIMER,
    }


# -- delivery ------------------------------------------------------------------
def caption(note: Dict[str, Any]) -> str:
    index = note["review"]["index"]["week_return"]
    head = f"<b>🧭 {note['title']} {note['week_label']}</b>"
    return head + ("" if index is None else f"\n코스피 한 주 {index:+.1f}%") + "\n지난주 돌아보기와 다음 주 일정입니다."


def text_summary(note: Dict[str, Any]) -> List[str]:
    """What goes out when the PDF cannot be made or sent."""
    lines = [caption(note), ""]
    for item in note["review"]["stocks"]:
        change = "시세 없음" if item["week_return"] is None else f"{item['week_return']:+.1f}%"
        lines.append(f"· {item['name']}: {change} · {item['verdict_end']}")
    lines += [f"⚠️ {line}" for line in note["problems"]]
    lines += ["", note["scorecard"]["summary"], "", f"<b>{note['preview']['label']} 일정</b>"]
    lines += [f"· {row['day']} {row['event']}" for row in note["preview"]["calendar"]] or ["· 모은 일정 없음"]
    return ["\n".join(lines)]


def notice_text(spec: MarketSpec, today: date) -> str:
    reopen = session_after(spec, today)
    return (
        f"🧭 오늘({today.month}월 {today.day}일)은 {spec.name} 증시 휴장일이라 여의도 수첩을 쉽니다. "
        f"다음 수첩은 {reopen.month}월 {reopen.day}일({weekly_calendar.WEEKDAYS_KO[reopen.weekday()]}) 저녁에 보냅니다."
    )


def write_files(note: Dict[str, Any], data_dir: Path) -> Tuple[Path, Optional[Path]]:
    folder = Path(data_dir) / "notes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{note['report_id']}.json").write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    html_text = render_weekly_html(note)
    html_path = folder / f"{note['report_id']}.html"
    html_path.write_text(html_text, encoding="utf-8")
    return html_path, html_to_pdf(html_text, folder / f"{note['title']} {note['trade_date']}.pdf")


def run_closed_day(
    spec: MarketSpec,
    settings: Any,
    store: Any,
    state: Dict[str, Any],
    sender: Any,
    archive: Any,
    now: datetime,
    dry_run: bool = False,
    force: bool = False,
    wait: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """What a closed day sends: the weekly edition, a one-line notice, or nothing (None).

    Each goes out once. ``force`` builds the weekly edition whatever the day is.
    """
    today = now.date()
    plan = WEEKLY if force else closed_day_plan(spec, today)
    if not plan:
        return None
    if plan == NOTICE:
        if dry_run:
            return {"status": "preview", "reason": "휴장 알림", "messages": [notice_text(spec, today)]}
        if state.get("closed_notice") == today.isoformat():
            return {"status": "skipped", "reason": "휴장 알림 이미 보냄"}
        if wait is not None and not wait(today):
            return {"status": "skipped", "reason": "휴장일(발송 시각 전)"}
        if sender.send_pending([notice_text(spec, today)]):
            return {"status": "send_failed", "reason": "휴장 알림 발송 실패"}
        state["closed_notice"] = today.isoformat()
        store.save_state(state)
        return {"status": "sent", "reason": "휴장 알림"}

    # A forced run while today's session is still open reviews up to the session before: today has no close yet.
    open_now = spec.is_session(today) and now.time() < SESSION_SETTLE
    until = spec.previous_session(today) if open_now else today
    sessions = review_sessions(spec, until)
    rid = weekly_report_id(spec, sessions)
    sent: Dict[str, Any] = state.setdefault("weekly_sent", {})
    if rid in sent and not force and not dry_run:
        return {"status": "skipped", "reason": "주간호 이미 발송함"}
    if not dry_run and not force and wait is not None and not wait(today):
        return {"status": "skipped", "reason": "휴장일(발송 시각 전)"}
    records = list(store.iter_records())
    picks = load_picks(settings.data_dir)
    frames = load_frames(spec, sessions[-1], now, pick_securities(spec, picks))
    note = build_weekly_note(spec, records, frames, picks, today, now, review_until=until)
    if note["problems"]:
        logger.warning("Weekly edition is missing data: %d item(s)", len(note["problems"]))
    if dry_run:
        return {
            "status": "preview",
            "reason": "주간호",
            "messages": text_summary(note),
            "note": note,
            "note_html": render_weekly_html(note),
        }
    _, pdf_path = write_files(note, settings.data_dir)
    delivered = "pdf" if pdf_path is not None and sender.send_document(str(pdf_path), caption(note)) else ""
    if not delivered and not sender.send_pending(text_summary(note)):
        delivered = "text"
    page = archive.save(note, pdf_path) if delivered and archive.configured else None
    store.append(
        note["trade_date"],
        {
            "type": "weekly_delivery",
            "report_id": rid,
            "channel": "telegram",
            "ok": bool(delivered),
            "format": delivered,
            "notion_page": page or "",
            "sent_at": datetime.now(spec.tz).isoformat(timespec="seconds") if delivered else None,
            "problems": note["problems"],
        },
    )
    if not delivered:
        return {"status": "send_failed", "reason": "주간호 발송 실패(다음 실행 때 다시 만듦)", "note": note}
    sent[rid] = datetime.now(spec.tz).isoformat(timespec="seconds")
    state["weekly_sent"] = dict(sorted(sent.items())[-60:])
    store.save_state(state)
    return {"status": "sent", "reason": "주간호", "note": note, "format": delivered}
