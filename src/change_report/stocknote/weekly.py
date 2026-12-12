# -*- coding: utf-8 -*-
"""Weekly edition (주간호): weekly note -> printable HTML.

Sent once on Sunday evening instead of the daily note. Part 1 looks back at
the finished week, part 2 lists what is scheduled for the next one. Like the
daily renderer it only arranges what the note holds: every number is put in
the note by code, and the weekly edition records no new verdict.
"""

from __future__ import annotations

import html
from typing import Any, Dict, List

from . import charts
from .render import STYLE_PATH, _e

WEEKLY_TITLE = "여의도 수첩 주간호"

WEEKLY_CSS = """
table.week { width: 100%; border-collapse: collapse; font-size: 8.4pt; margin: 1mm 0 2mm; }
table.week th, table.week td { border-bottom: .5px solid #d1d5db; padding: 1mm .8mm; text-align: left; vertical-align: top; }
table.week th { font-size: 7.4pt; color: #6b7280; font-weight: 600; }
table.week td.num, table.week th.num { text-align: right; white-space: nowrap; }
.up { color: #b42318; } .down { color: #1d4ed8; }
.part { font-size: 8pt; letter-spacing: .1em; color: #6b7280; margin-bottom: 1mm; }
.letter { padding: 2mm 2.5mm; background: #f7f4ec; border-left: 2px solid #8a6d2f; margin: 2mm 0 3mm; }
.letter p { margin: 0 0 1.2mm; } .letter .sign { text-align: right; font-size: 8pt; color: #6b7280; margin: 0; }
.day { display: inline-block; min-width: 9mm; color: #6b7280; font-size: 7.8pt; }
.key { color: #b42318; font-weight: 700; }
.empty { color: #6b7280; }
.cover svg.chart { max-height: 36mm; }
"""


def _pct(value: Any, unit: str = "%") -> str:
    """A signed number in the market's colours (red up, blue down). None shows as a dash."""
    if value is None:
        return '<span class="empty">-</span>'
    tone = "up" if value > 0 else "down" if value < 0 else ""
    return f'<span class="{tone}">{value:+.1f}{unit}</span>'


def _table(head: List[str], rows: List[List[str]], numeric: List[int] = ()) -> str:
    def cell(tag: str, index: int, text: str) -> str:
        return f'<{tag}{" class=num" if index in numeric else ""}>{text}</{tag}>'
    out = "<tr>" + "".join(cell("th", i, _e(text)) for i, text in enumerate(head)) + "</tr>"
    out += "".join("<tr>" + "".join(cell("td", i, text) for i, text in enumerate(row)) + "</tr>" for row in rows)
    return f'<table class="week">{out}</table>'


def _bullets(lines: List[str]) -> str:
    return "<ul>" + "".join(f"<li>{_e(line)}</li>" for line in lines) + "</ul>"


def _cover(note: Dict[str, Any]) -> str:
    letter = "".join(f"<p>{_e(line)}</p>" for line in note.get("letter") or [])
    rows = [[_e(item["name"]), _pct(item["week_return"]), _pct(item["vs_index"], "%p"),
             _e(item["verdict_start"]) + (" → " + _e(item["verdict_end"]) if item["verdict_end"] != item["verdict_start"] else ""),
             _e(item["headline"])]
            for item in note["review"]["stocks"]]
    index = note["review"]["index"]
    chart = charts.render_svg(note["review"]["chart"], height=180) if note["review"].get("chart") else ""
    return (
        '<section class="page cover">'
        f'<div class="brand">{_e(note.get("title") or WEEKLY_TITLE)}</div>'
        f'<h1>{_e(note["week_label"])}</h1>'
        f'<p class="meta">{_e(note["sent_label"])} · {_e(note["report_id"])}</p>'
        + (f'<div class="letter">{letter}<p class="sign">항해사 멀린 올림</p></div>' if letter else "")
        + '<div class="part">1부 · 지난주 돌아보기</div><h2>한 주 한눈에</h2>'
        f'<p>{_e(index["name"])} {_e(index["close"])} · 한 주 {_pct(index["week_return"])} '
        f'<span class="small">({_e(index["range"])})</span></p>'
        + _table(["종목", "한 주", "코스피 대비", "판정", "한 줄"], rows, numeric=[1, 2])
        + (f'<figure>{chart}<figcaption>{_e(note["review"]["chart"]["title"])} · {_e(note["review"]["chart"]["source"])}</figcaption></figure>' if chart else "")
        + "".join(f'<p class="warn">{_e(line)}</p>' for line in note.get("problems") or [])
        + '<p class="small">주간호는 새 판정을 내리지 않습니다. 판정 칸은 그 주의 첫 수첩과 마지막 수첩에 적힌 판정입니다.</p>'
        "</section>"
    )


def _diary(note: Dict[str, Any]) -> str:
    parts = ['<section class="page"><div class="part">1부 · 지난주 돌아보기</div><h2>한 주 일지</h2>']
    for stock in note["review"]["stocks"]:
        parts.append(f'<h3>{_e(stock["name"])} <span class="small">한 주 {_pct(stock["week_return"])}</span></h3>')
        if stock["diary"]:
            parts.append("<ul>" + "".join(
                f'<li><span class="day">{_e(item["day"])}</span>'
                + (f'<span class="key">{_e(item["mark"])}</span> ' if item.get("mark") else "")
                + f'{_e(item["text"])}</li>' for item in stock["diary"]) + "</ul>")
        else:
            parts.append('<p class="empty">기록할 변화 없음</p>')
    if note.get("monthly"):
        parts += ["<h3>이번 주에 나온 월간 통계</h3>", _bullets(note["monthly"])]
    parts.append("</section>")
    return "".join(parts)


def _scorecards(note: Dict[str, Any]) -> str:
    score = note["scorecard"]
    rows = [[_e(item["date"]), _e(item["name"]), _e(item["verdict"]), _pct(item["stock_return"]),
             _pct(item["index_return"]), _e(item["result"])] for item in score["rows"]]
    picks = note["broadcast_scorecard"]
    pick_rows = [[_e(item["date"]), _e(item["name"]), _e(item["who"]), _pct(item["stock_return"]),
                  _pct(item["vs_index"], "%p")] for item in picks["rows"]]
    body = ['<section class="page"><div class="part">1부 · 지난주 돌아보기</div><h2>성적표</h2>',
            "<h3>멀린 판정 성적</h3>", f'<p>{_e(score["summary"])}</p>']
    body.append(_table(["판정일", "종목", "판정", "종목", "코스피", "결과"], rows, numeric=[3, 4]) if rows
                else '<p class="empty">이번 주에 채점이 끝난 판정이 없습니다.</p>')
    body.append(f'<p class="small">{_e(score["method"])}</p>')
    body += ["<h3>방송 유망주 성적</h3>", f'<p>{_e(picks["summary"])}</p>']
    body.append(_table(["언급일", "종목", "누가", "그 뒤 주가", "코스피 대비"], pick_rows, numeric=[3, 4]) if pick_rows
                else '<p class="empty">채점할 만큼 시간이 지난 유망주가 아직 없습니다.</p>')
    body.append(f'<p class="small">{_e(picks["method"])}</p>')
    if picks.get("this_week"):
        body.append(f'<p class="small">이번 주에 방송이 꼽은 종목(채점 전): {_e(", ".join(picks["this_week"]))}</p>')
    body.append("</section>")
    return "".join(body)


def _calendar(note: Dict[str, Any]) -> str:
    preview = note["preview"]
    rows = [[_e(item["day"]), ('<span class="key">★</span> ' if item.get("key") else "") + _e(item["event"]),
             _e(item["related"]), _e(item["source"])] for item in preview["calendar"]]
    return (
        '<section class="page"><div class="part">2부 · 다음 주 미리보기</div>'
        f'<h2>{_e(preview["label"])} 일정표</h2>'
        + (_table(["날짜", "일정", "관련 종목", "출처"], rows) if rows else '<p class="empty">모은 일정이 없습니다.</p>')
        + '<p class="small">★는 관심 종목에 직접 닿는 일정입니다. 날짜와 시각은 각 기관이 공개한 일정표에서 프로그램이 가져왔고, 바뀔 수 있습니다.</p>'
        + (("<h3>일정을 확인하지 못한 자료</h3>" + _bullets(preview["missing"])) if preview.get("missing") else "")
        + ((f'<h3>조커의 주간 위험 점검</h3><p>{_e(note["joker"])}</p>') if note.get("joker") else "")
        + "</section>"
    )


def _watch(note: Dict[str, Any]) -> str:
    preview = note["preview"]
    parts = ['<section class="page"><div class="part">2부 · 다음 주 미리보기</div><h2>종목별 다음 주에 볼 것</h2>']
    for stock in preview["stocks"]:
        parts.append(f'<h3>{_e(stock["name"])} <span class="small">마지막 판정 {_e(stock["verdict"])}</span></h3>')
        parts.append(_bullets(stock["watch"]))
    parts.append('<p class="small">미리보기는 주가를 예측하지 않습니다. 어떤 숫자가 나오면 무엇을 확인할지만 적고, '
                 "판정은 다음 거래일 저녁 수첩에서 그날 자료로 다시 내립니다.</p>")
    parts.append("<h3>자료와 출처</h3>" + _bullets(note["sources"]))
    parts.append(f'<p class="disclaimer">{_e(note["disclaimer"])}</p></section>')
    return "".join(parts)


def render_weekly_html(note: Dict[str, Any], css: str = "") -> str:
    css = (css or STYLE_PATH.read_text(encoding="utf-8")) + WEEKLY_CSS
    if note.get("sample"):
        stamp = str(note["sample"]).replace("\\", "").replace('"', "'")
        css += f'\n@page {{ @top-center {{ content: "{stamp}"; font-size: 6.6pt; color: #b42318; }} }}\n'
    pages = [_cover(note), _diary(note), _scorecards(note), _calendar(note), _watch(note)]
    return (
        '<!DOCTYPE html><html lang="ko"><head><meta charset="utf-8">'
        f"<title>{html.escape(note.get('title') or WEEKLY_TITLE)} {_e(note['week_label'])}</title><style>{css}</style></head>"
        f"<body>{''.join(pages)}</body></html>"
    )
