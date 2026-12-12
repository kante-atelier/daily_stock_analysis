# -*- coding: utf-8 -*-
"""note.json -> printable HTML (skeleton layout; 서당 will supply the final design).

The renderer only arranges what the note holds. It computes no numbers.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Dict, List, Set

from . import charts
from ..broadcast import CHECK_LABEL as BROADCAST_CHECK_LABEL
from .glossary import STATUS_LABEL, Term, find_terms

STYLE_PATH = Path(__file__).with_name("style.css")
_REF_RE = re.compile(r"\[(E\d+)\]")


def _e(text: Any) -> str:
    return html.escape(str(text or ""), quote=False)


def _with_refs(text: str) -> str:
    """Escape, then show card tags as small superscripts that point to the source list."""
    return _REF_RE.sub(r'<sup class="ref">\1</sup>', _e(text))


def _list(items: List[Dict[str, Any]]) -> str:
    return "<ul>" + "".join(f"<li>{_with_refs(item['text'])}</li>" for item in items) + "</ul>"


def _section(title: str, items: List[Dict[str, Any]]) -> str:
    return f"<h3>{_e(title)}</h3>{_list(items)}" if items else ""


class _Terms:
    """Short explanations shown once, at the first page where a term appears."""

    def __init__(self) -> None:
        self.seen: Set[str] = set()

    def box(self, texts: List[str], all_terms: List[Term]) -> str:
        hits = [term for term in find_terms(texts, all_terms) if term.id not in self.seen]
        if not hits:
            return ""
        self.seen.update(term.id for term in hits)
        rows = "".join(
            f'<li><b>{_e(term.term)}</b> {_e(term.short)}'
            + (f' <span class="draft">{_e(STATUS_LABEL[term.status])}</span>' if term.status == "draft" else "")
            + "</li>"
            for term in hits
        )
        return f'<aside class="terms"><div class="terms-title">용어 풀이</div><ul>{rows}</ul></aside>'


def _summary_page(note: Dict[str, Any]) -> str:
    rows = "".join(
        f"<tr><td>{_e(item['name'])}</td><td class=\"verdict v-{_e(item['verdict'])}\">{_e(item['verdict'])}</td>"
        f"<td>{_e(item['confidence'])}</td><td>{_e(item['status'])}{' · 판정 바뀜' if item['flipped'] else ''}</td></tr>"
        for item in note["summary"]["verdicts"]
    )
    market = "".join(f"<li>{_with_refs(line)}</li>" for line in note["market"]["lines"])
    flipped = ", ".join(note["summary"]["flipped"]) or "없음"
    return (
        '<section class="page cover">'
        f'<div class="brand">{_e(note.get("title") or "주식노트")}</div>'
        f'<h1>{_e(note["trade_date"])}({_e(note["weekday"])})</h1>'
        f'<p class="meta">{_e(note["session_label"])} · 정보 마감 {_e(note["cutoff"][11:16])} · {_e(note["report_id"])}</p>'
        f'<p class="note">{_e(note["session_note"])}</p>'
        "<h2>오늘 한 장</h2>"
        f"<h3>시장</h3><ul>{market}</ul>"
        '<h3>관심 종목 판정</h3><table class="verdicts"><tr><th>종목</th><th>판정</th><th>확신</th><th>상태</th></tr>'
        f"{rows}</table>"
        f'<p>판정이 바뀐 종목: {_e(flipped)}</p>'
        '<p class="small">판정은 발송 뒤 처음 거래할 수 있는 시가부터 5거래일·20거래일째 종가까지 종목 주가 수익률이 '
        "시장 가격지수 수익률보다 높을지를 봅니다. 배당은 넣지 않으며, 보류는 채점하지 않습니다.</p>"
        "</section>"
    )


def _news_page(note: Dict[str, Any], terms: "_Terms", all_terms: List[Term]) -> str:
    items = note.get("news", {}).get("items", [])
    if not items:
        return ""
    rows = []
    for item in items:
        link = html.escape(item["url"], quote=True)
        head = f'<div class="news-head"><a href="{link}">{_e(item["title"])}</a> <span class="small">{_e(item["outlet"])} · {_e(item["published"][11:16])}</span></div>'
        body = "".join(f"<li>{_e(line)}</li>" for line in item["summary"])
        rows.append(f'<div class="news-item">{head}' + (f"<ul>{body}</ul>" if body else "") + "</div>")
    texts = [item["title"] for item in items] + [line for item in items for line in item["summary"]]
    return (
        '<section class="page news"><h2>오늘의 기사</h2>'
        '<p class="small">언론사 기사를 AI가 요약한 글입니다. 시장 설명용이며 판정에는 쓰지 않았습니다. '
        "요약의 숫자는 기사 본문에 있는 것만 남겼습니다. 원문은 제목을 누르면 열립니다.</p>"
        + "".join(rows) + terms.box(texts, all_terms) + "</section>"
    )


def _who(item: Dict[str, Any]) -> str:
    who = item.get("speaker", "")
    return who + (f" ({item['affiliation']})" if item.get("affiliation") else "")


def _time(item: Dict[str, Any]) -> str:
    if not item.get("time"):
        return ""
    return f' <a class="time" href="{html.escape(item.get("link", ""), quote=True)}">▶ {_e(item["time"])}</a>'


def _check_box(check: Dict[str, Any]) -> str:
    if not check:
        return ""
    head = f'{_e(BROADCAST_CHECK_LABEL)} ─ <b>{_e(check["verdict"])}</b>'
    if check.get("reused"):
        head += f' <span class="small">({_e(check["date"])} 확인)</span>'
    rows = [f"<li>{_e(line)}</li>" for line in check.get("lines", [])]
    if check.get("watch"):
        rows.append(f"<li>틀어질 때: {_e(check['watch'])}</li>")
    if check.get("note"):
        rows.append(f"<li>{_e(check['note'])}</li>")
    facts = "".join(f"<li>{_e(fact)}</li>" for fact in check.get("facts", []))
    return (f'<div class="ai-check"><div>{head}</div><ul>{"".join(rows)}</ul>'
            + (f'<details><summary class="small">확인에 쓴 자료</summary><ul class="small">{facts}</ul></details>' if facts else "")
            + "</div>")


def _broadcast_pages(note: Dict[str, Any], terms: "_Terms", all_terms: List[Term]) -> List[str]:
    digest = note.get("broadcast") or {}
    if digest.get("status") in ("no_videos", "failed") and digest.get("notes"):
        return ['<section class="page broadcast"><h2>오늘의 방송</h2><ul class="small">'
                + "".join(f"<li>{_e(line)}</li>" for line in digest["notes"]) + "</ul></section>"]
    if digest.get("status") != "ok":
        return []
    overview, picks = digest.get("overview", {}), digest.get("picks", {})
    first = ['<section class="page broadcast"><h2>오늘의 방송 한눈에</h2>',
             '<p class="small">유튜브 주식 방송 출연자의 의견을 AI(Gemini)가 정리한 글입니다. 판정에는 쓰지 않았습니다.</p>']
    if overview.get("common"):
        first.append("<h3>여러 방송이 같이 말한 것</h3><ul>" + "".join(f"<li>{_e(x)}</li>" for x in overview["common"]) + "</ul>")
    if overview.get("split"):
        first.append("<h3>의견이 갈린 것</h3><ul>" + "".join(f"<li>{_e(x)}</li>" for x in overview["split"]) + "</ul>")
    rows = []
    for stock in note["stocks"]:
        mentions = stock.get("broadcast", {}).get("mentions", [])
        text = "; ".join(f"{m['program']} {m['speaker']} {m['summary'] or m['stance']}" for m in mentions[:2]) or "언급 없음"
        rows.append(f"<li><b>{_e(stock['name'])}</b> {_e(text)}</li>")
    first.append("<h3>내 종목 언급</h3><ul>" + "".join(rows) + "</ul>")
    if overview.get("numbers"):
        first.append("<h3>확인할 숫자</h3><ul>" + "".join(
            f"<li>{_e(item['text'])} <span class=\"small\">{_e(item['program'])} {_e(item['speaker'])}</span>{_time(item)}</li>"
            for item in overview["numbers"]) + "</ul>")
    if digest.get("notes"):
        first.append('<p class="small">' + _e(" · ".join(digest["notes"])) + "</p>")
    first.append("</section>")
    pages = ["".join(first)]

    picks_page = ['<section class="page broadcast picks"><h2>방송이 꼽은 유망 종목·업종</h2>',
                  '<p class="small">출연자 의견입니다. 멀린이 고른 종목이 아닙니다.</p>']
    if picks.get("today"):
        picks_page.append("<h3>오늘 새로 나온 것</h3>")
        for pick in picks["today"]:
            flag = "" if pick.get("has_numbers") else ' <span class="flag">⚠ 근거 숫자 없음</span>'
            kind = " (업종)" if pick.get("kind") == "sector" else ""
            body = [f'<div class="bc-pick"><div class="pick-head"><b>{_e(pick["name"])}</b>{kind} · {_e(pick["tone"])}{flag}</div>',
                    f'<div class="small">{_e(pick["program"])} · {_e(_who(pick))}{_time(pick)}</div><ul>',
                    f"<li>말한 것: {_e(pick['claim'])}" + (f" (기간 {_e(pick['horizon'])})" if pick.get("horizon") else "") + "</li>"]
            if pick.get("basis"):
                body.append(f"<li>근거: {_e(pick['basis'])}</li>")
            if pick.get("condition"):
                body.append(f"<li>조건: {_e(pick['condition'])}</li>")
            body.append("</ul>" + _check_box(pick.get("check") or {}) + "</div>")
            picks_page.append("".join(body))
    else:
        picks_page.append("<p>오늘은 유망하다고 꼽은 종목·업종이 없었습니다.</p>")
    if picks.get("repeated"):
        rows = []
        for item in picks["repeated"]:
            move = f" · 첫 언급 뒤 {item['move_pct']:+.1f}%" if item.get("move_pct") is not None else ""
            rows.append(f"<li><b>{_e(item['name'])}</b> {item['count']}회 · {len(item['programs'])}개 방송 "
                        f"({_e(', '.join(item['programs']))}) · 처음 {_e(item['first'])}{_e(move)}</li>")
        picks_page.append("<h3>여러 번 나온 것 (최근 2주)</h3><ul>" + "".join(rows) + "</ul>")
    if picks.get("warnings"):
        picks_page.append("<h3>조심하라고 한 것</h3><ul>" + "".join(
            f"<li><b>{_e(item['name'])}</b> {_e(item['program'])}: {_e(item['claim'])}{_time(item)}</li>"
            for item in picks["warnings"]) + "</ul>")
    picks_page.append("</section>")
    pages.append("".join(picks_page))

    for program in digest.get("programs", []):
        parts = [f'<section class="page broadcast program"><h2>{_e(program["program"])}</h2>',
                 f'<p class="small">{_e(program["channel"])} · <a href="{html.escape(program["url"], quote=True)}">'
                 f'{_e(program["title"])}</a> · {_e(program["published"][11:16])} 업로드</p>']
        if program.get("source") == "자막":
            parts.append('<p class="small">자막으로 정리했습니다(화면 차트는 보지 않음).</p>')
        if program.get("clipped_minutes"):
            parts.append(f'<p class="small">앞부분 {program["clipped_minutes"]}분만 분석</p>')
        if program.get("speakers"):
            cast = ", ".join(_who({"speaker": s["name"], "affiliation": s["affiliation"]}) for s in program["speakers"])
            parts.append(f'<p class="small">출연: {_e(cast)}</p>')
        if program.get("outlook"):
            parts.append("<h3>시장 전망</h3><ul>" + "".join(f"<li>{_e(x)}</li>" for x in program["outlook"]) + "</ul>")
        for claim in program.get("claims", []):
            rows = [f"<li>근거: {_e(claim['basis'])}</li>" if claim.get("basis") else "",
                    f"<li>조건: {_e(claim['condition'])}</li>" if claim.get("condition") else "",
                    f"<li>반대 의견: {_e(claim['counter'])}</li>" if claim.get("counter") else ""]
            parts.append(f'<div class="claim"><b>{_e(_who(claim))}</b>: {_e(claim["claim"])}{_time(claim)}'
                         f'<ul>{"".join(rows)}</ul></div>')
        if program.get("charts"):
            parts.append("<h3>화면 자료</h3><ul>" + "".join(f"<li>{_e(c['what'])}{_time(c)}</li>" for c in program["charts"]) + "</ul>")
        if program.get("sectors"):
            parts.append(f'<p class="small">다룬 업종·종목: {_e(", ".join(program["sectors"]))}</p>')
        texts = list(program.get("outlook", [])) + [claim["claim"] for claim in program.get("claims", [])]
        parts.append(terms.box(texts, all_terms) + "</section>")
        pages.append("".join(parts))
    return pages


def _stock_broadcast_box(stock: Dict[str, Any]) -> str:
    info = stock.get("broadcast") or {}
    if info.get("status") != "ok":
        return ""
    mentions = info.get("mentions") or []
    if not mentions:
        return '<div class="bc-box"><h3>방송에서 나온 말</h3><p class="small">오늘 세 방송에서 언급 없음</p></div>'
    rows = "".join(
        f"<li>{_e(m['program'])} · {_e(_who(m))}: {_e(m['summary'] or m['stance'])}"
        + (f" <span class=\"small\">근거: {_e(m['basis'])}</span>" if m.get("basis") else "") + _time(m) + "</li>"
        for m in mentions[:4])
    return f'<div class="bc-box"><h3>방송에서 나온 말</h3><p class="small">출연자 의견, 판정 밖</p><ul>{rows}</ul></div>'


def _tracking_box(tracking: Dict[str, Any]) -> str:
    cards, untracked = tracking.get("cards") or [], tracking.get("untracked") or []
    missing = tracking.get("missing") or []
    if not cards and not untracked and not missing:
        return ""

    def when(card: Dict[str, Any]) -> str:
        if not card.get("monthly"):
            return _e(card["as_of"])
        text = f'{_e(card["as_of"])}월분 · {_e(card.get("released_label") or "공표")} {_e(card.get("released") or "미표시")}'
        return text + (' · <b class="new-month">새 달</b>' if card.get("fresh") else "")

    rows = [f'<li>{_e(card["label"])}: <b>{_e(card["value"])}</b> <span class="small">({when(card)} · '
            f'{_e(card["source"])} {_e(card["id"])})</span></li>' for card in cards]
    rows += [f'<li class="untracked">자료 빠짐: {_e(line)}</li>' for line in missing]
    rows += [f'<li class="untracked">미추적: {_e(item.get("item", ""))} <span class="small">({_e(item.get("reason", ""))})</span></li>'
             for item in untracked]
    return '<div class="tracking"><h3>특별 추적</h3><ul>' + "".join(rows) + "</ul></div>"


def _stock_page(stock: Dict[str, Any], terms: _Terms, all_terms: List[Term], long_terms: List[Term]) -> str:
    head = [f'<h2>{_e(stock["name"])} <span class="code">{_e(stock["code"])}</span></h2>']
    verdict = f'판정 <b class="verdict v-{_e(stock["verdict"])}">{_e(stock["verdict"])}</b>'
    if stock["confidence"]:
        verdict += f" · 확신 {_e(stock['confidence'])}"
    verdict += f" · {_e(stock['status'])}"
    if stock["previous"]:
        verdict += f" · 이전 {_e(stock['previous'])}"
    head.append(f'<p class="verdict-line">{verdict}</p>')
    if stock["outlook_text"]:
        head.append(f'<p class="small">지수보다 나을 가능성: {_e(stock["outlook_text"])}</p>')
    for note in stock["adjustments"]:
        head.append(f'<p class="warn">{_e(note)}</p>')
    if stock["joker"]:
        head.append(f'<p class="small">{_e(stock["joker"])}</p>')
    chart = charts.render_svg(stock["chart"]) if stock.get("chart") else ""
    if chart:
        head.append(f'<figure>{chart}<figcaption>{_e(stock["chart"]["title"])} · {_e(stock["chart"]["source"])}</figcaption></figure>')
    body = [
        _section("오늘 달라진 사실", stock["changes"]) or "<h3>오늘 달라진 사실</h3><p>확인된 변화 없음</p>",
        _section("해석(가설)", stock["hypotheses"]),
        _section("이 전망이 틀릴 수 있는 위험", stock["risks"]),
        _section("반대 근거(독립 검토)", stock["counterpoints"]),
        _section("이 판정을 버려야 할 때", stock["invalidation"]),
    ]
    if stock.get("debate"):
        debate = stock["debate"]
        body.append(f"<h3>토론 ({_e(debate.get('reason', ''))})</h3>")
        body.append(_list([{"text": f"상승 측: {item['text']}"} for item in debate.get("bull", [])]
                          + [{"text": f"하락 측: {item['text']}"} for item in debate.get("bear", [])]))
    body.append(_tracking_box(stock.get("tracking") or {}))
    body.append(_stock_broadcast_box(stock))
    status = " · ".join(f"{item['topic']} {item['status']}" for item in stock["data_status"])
    body.append(f'<p class="small">자료 상태: {_e(status)}</p>')
    texts = [item["text"] for key in ("changes", "hypotheses", "risks", "counterpoints", "invalidation")
             for item in stock[key]] + [stock["status"]]
    body.append(terms.box(texts, all_terms))
    deep = [term.term for term in find_terms(texts, long_terms)]
    if deep:
        body.append(f'<p class="small">자세한 설명은 뒤쪽 「깊이 보기: {_e(", ".join(deep))}」에 있습니다.</p>')
    return '<section class="page stock">' + "".join(head + body) + "</section>"


def _deep_page(item: Dict[str, Any]) -> str:
    parts = [f'<section class="page deep"><h2>깊이 보기: {_e(item["term"])}</h2>',
             f'<p class="lead">{_e(item["short"])}</p>']
    parts += [f"<p>{_e(paragraph)}</p>" for paragraph in item.get("long", [])]
    data = item.get("chart_data")
    if data:
        parts.append(f'<figure>{charts.render_svg(data)}<figcaption>{_e(data["title"])} · {_e(data["source"])}</figcaption></figure>')
    if item.get("status") == "draft":
        parts.append(f'<p class="draft">{_e(STATUS_LABEL["draft"])}</p>')
    parts.append("</section>")
    return "".join(parts)


def _sources_page(note: Dict[str, Any]) -> str:
    rows = []
    for stock in note["stocks"]:
        for card in stock["cards"]:
            link = f' <a href="{html.escape(card["url"], quote=True)}">원문</a>' if card.get("url") else ""
            rows.append(f'<li><b>{_e(card["id"])}</b> {_e(stock["name"])} · {_e(card["label"])}: {_e(card["value"])}'
                        f' · 기준 {_e(card["as_of"])} · {_e(card["source"])}{link}</li>')
    for card in note["market"]["cards"]:
        rows.append(f'<li><b>{_e(card["id"])}</b> 시장 · {_e(card["label"])}: {_e(card["value"])}'
                    f' · 기준 {_e(card["as_of"])} · {_e(card["source"])}</li>')
    sources = "".join(f'<li>{_e(item["name"])}: {_e(item["use"])}</li>' for item in note["sources"])
    ops = "".join(f"<li>{_e(line)}</li>" for line in note["ops_notes"] + note["problems"])
    return (
        '<section class="page sources"><h2>근거와 출처</h2>'
        f'<ul class="cards">{"".join(rows)}</ul>'
        f"<h3>사용한 자료원</h3><ul>{sources}</ul>"
        + (f"<h3>운영 메모</h3><ul>{ops}</ul>" if ops else "")
        + f'<p class="small">판정 잠금 {_e(note["lock"]["hash"][:16])} · {_e(note["lock"]["locked_at"])}</p>'
        f'<p class="disclaimer">{_e(note["disclaimer"])}</p></section>'
    )


def render_html(note: Dict[str, Any], css: str = "") -> str:
    css = css or STYLE_PATH.read_text(encoding="utf-8")
    glossary = note.get("glossary", {})
    all_terms = [Term(id=item["id"], term=item["term"], level="short", short=item["short"],
                      aliases=list(item.get("aliases") or [item["term"]]), status=item.get("status", "draft"))
                 for item in glossary.get("short", [])]
    terms = _Terms()
    if note.get("sample"):
        # Stamp every printed page (page margin box), so a sample can never pass for a real note.
        stamp = str(note["sample"]).replace("\\", "").replace('"', "'")
        css += f'\n@page {{ @top-center {{ content: "{stamp}"; font-size: 6.6pt; color: #b42318; }} }}\n'
    pages = [_summary_page(note)]
    long_terms = [Term(id=item["id"], term=item["term"], level="long", short=item["short"],
                       aliases=list(item.get("aliases") or [item["term"]]))
                  for item in glossary.get("long", [])]
    news_page = _news_page(note, terms, all_terms)
    if news_page:
        pages.append(news_page)
    pages += _broadcast_pages(note, terms, all_terms)
    pages += [_stock_page(stock, terms, all_terms, long_terms) for stock in note["stocks"]]
    pages += [_deep_page(item) for item in glossary.get("long", [])]
    pages.append(_sources_page(note))
    return (
        "<!DOCTYPE html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        f"<title>{_e(note.get('title') or '주식노트')} {_e(note['trade_date'])}</title><style>{css}</style></head>"
        f"<body>{''.join(pages)}</body></html>"
    )
