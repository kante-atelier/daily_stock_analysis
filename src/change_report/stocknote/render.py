# -*- coding: utf-8 -*-
"""note.json -> printable HTML (skeleton layout; 서당 will supply the final design).

The renderer only arranges what the note holds. It computes no numbers.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Dict, List, Set

from . import charts, icons
from .news import MY_STOCKS
from .news import categorize as news_categorize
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


def _badge(item: Dict[str, Any], size: float = 6.2) -> str:
    badge = item.get("badge") or {}
    return icons.monogram(badge.get("text") or icons.default_monogram(item.get("name", "")),
                          badge.get("color") or "#4b5563", size)


def _verdict_tag(verdict: str, confidence: str = "") -> str:
    return (f'<span class="vtag">{icons.verdict_icon(verdict)}<b class="verdict v-{_e(verdict)}">{_e(verdict)}</b>'
            f'{icons.confidence_dots(confidence)}</span>')


def _change_text(change: Dict[str, Any]) -> str:
    if not change or change.get("value") is None:
        return '<span class="chg flat">-</span>'
    return f'<span class="chg {icons.change_class(change["value"])}">{_e(change["text"])}</span>'


def _legend() -> str:
    verdicts = "".join(
        f'<li>{icons.verdict_icon(row["verdict"], 3.6)}<span><b>{_e(row["verdict"])}</b><br><small>{_e(row["meaning"])}</small></span></li>'
        for row in icons.legend_rows()
    )
    dots = " · ".join(f'{icons.confidence_dots(level)} {_e(level)}' for level in icons.CONFIDENCE_DOTS)
    moods = "".join(
        f'<span class="mood-step">{icons.mood_icon(key, 4.6)}<span>{_e(label)}<br>'
        f'<small>{_e(icons.MOOD_RANGE[key])}</small></span></span>'
        for _floor, key, label in icons.MOOD_SCALE
    )
    return (
        f'<aside class="legend"><div class="legend-title">판정표 (5·20거래일, 코스피 대비) <span class="legend-dots">확신 {dots}</span></div>'
        f'<ul class="legend-verdicts">{verdicts}</ul>'
        f'<div class="legend-title">증시 날씨 (코스피 하루 등락률 기준)</div><div class="mood-scale">{moods}</div>'
        "</aside>"
    )


FONT_DIR = Path(__file__).with_name("fonts")
POP_FONT = FONT_DIR / "BlackHanSans-Regular.ttf"  # SIL Open Font License (fonts/OFL.txt)


def _pop_font_css() -> str:
    """Embed the POP display font only on loud days, so calm notes stay light."""
    if not POP_FONT.exists():
        return ""
    import base64

    data = base64.b64encode(POP_FONT.read_bytes()).decode("ascii")
    return f'@font-face {{ font-family: "MerlinPop"; src: url(data:font/ttf;base64,{data}) format("truetype"); }}\n'


def _tone_banner(tone: Dict[str, Any]) -> str:
    level, reasons = tone.get("level", "calm"), tone.get("reasons") or []
    if level == "big":
        items = "".join(f'<span class="pop-reason">{_e(reason)}</span>' for reason in reasons)
        return ('<div class="pop-banner">'
                f'<div class="pop-burst">{icons.burst(["오늘은", "큰 날!"], 20)}</div>'
                f'<div class="pop-text"><div class="pop-title">놓치면 안 되는 날</div><div class="pop-reasons">{items}</div></div></div>')
    if level == "notable":
        return ('<div class="notable-banner"><b>오늘 주목</b> '
                + " · ".join(_e(reason) for reason in reasons) + "</div>")
    return ""


def _summary_page(note: Dict[str, Any]) -> str:
    market = note["market"]
    mood = market.get("mood") or {"key": "unknown", "label": "자료 없음"}
    index = market.get("index") or {}
    index_line = ""
    if index.get("value"):
        index_line = (f'<div class="index-line">{_e(index.get("label"))} <b>{_e(index["value"])}</b> '
                      f'{_change_text(index.get("change") or {})}</div>')
    spark = icons.sparkline(index.get("spark") or [], color="#2f5d8a", width=34, height=9)
    others = [line for line in market["lines"] if not index.get("label") or not line.startswith(index["label"])]
    macro = "<br>".join(_with_refs(line) for line in others)
    weather = (
        '<div class="weather">'
        f'<div class="weather-icon">{icons.mood_icon(mood["key"], 13)}</div>'
        f'<div class="weather-text"><div class="small">오늘의 증시 날씨</div><div class="weather-label">{_e(mood["label"])}</div>'
        f"{index_line}" + (f'<div class="macro">{macro}</div>' if macro else "") + "</div>"
        + (f'<div class="weather-spark">{spark}<div class="tiny">최근 20거래일</div></div>' if spark else "")
        + "</div>"
    )
    rows = []
    for item in note["summary"]["verdicts"]:
        line = icons.sparkline(item.get("spark") or [], base=item.get("spark_base") or None,
                               color=icons.VERDICTS.get(item["verdict"], ("#4b5563", ""))[0])
        flipped = '<span class="flip">판정 바뀜</span>' if item["flipped"] else ""
        if item.get("alert") == "big":
            flipped += '<span class="pop-tag">주목!!</span>'
        rows.append(
            f'<div class="vrow alert-{_e(item.get("alert") or "none")}">'
            f'<div class="vbadge">{_badge(item)}</div>'
            f'<div class="vname"><b>{_e(item["name"])}</b>{flipped}<div class="tiny">{_e(str(item["status"]).split(" · ")[0])}</div></div>'
            f'<div class="vverdict">{_verdict_tag(item["verdict"], item["confidence"])}</div>'
            f'<div class="vchg">{_change_text(item.get("change") or {})}</div>'
            f'<div class="vspark">{line}</div>'
            "</div>"
        )
    return (
        '<section class="page cover">'
        f'<div class="brand">멀린 주식노트</div>'
        f'<h1>{_e(note["trade_date"])}({_e(note["weekday"])})</h1>'
        f'<p class="meta">{_e(note["session_label"])} · 정보 마감 {_e(note["cutoff"][11:16])}</p>'
        f'<p class="note">{_e(note["session_note"])}</p>'
        + _tone_banner(note.get("tone") or {})
        + f"{weather}"
        + '<h3>관심 종목</h3><div class="vhead"><span></span><span>종목</span><span>판정·확신</span>'
        '<span>오늘</span><span>20일 흐름(회색 코스피)</span></div>'
        + "".join(rows)
        + _legend()
        + "</section>"
    )


def _news_entry(item: Dict[str, Any], held: List[str]) -> str:
    link = html.escape(item["url"], quote=True)
    also = [name for name in item.get("stocks", []) if name not in held[:1]]
    tags = f' <span class="tag">함께: {_e(", ".join(also))}</span>' if also else ""
    head = (f'<div class="news-head"><a href="{link}">{_e(item["title"])}</a>{tags} '
            f'<span class="tiny">{_e(item["outlet"])} {_e(item["published"][11:16])}</span></div>')
    summary = list(item.get("summary") or [])
    body = ""
    if summary:
        body = f'<p class="news-lead">{_e(summary[0])}</p>'
        if summary[1:]:
            body += '<ul class="news-more">' + "".join(f"<li>{_e(line)}</li>" for line in summary[1:]) + "</ul>"
    return f'<div class="news-item">{head}{body}</div>'


def _news_page(note: Dict[str, Any], terms: "_Terms", all_terms: List[Term]) -> str:
    items = note.get("news", {}).get("items", [])
    if not items:
        return ""
    order = [stock["name"] for stock in note["stocks"]]
    groups: Dict[str, List[Dict[str, Any]]] = {}
    rank = lambda item: min([order.index(name) for name in item.get("stocks", []) if name in order] or [99])  # noqa: E731
    for item in sorted(items, key=rank):  # stable: keeps time order inside one stock
        category = item.get("category") or news_categorize(item["title"], item.get("summary", []), item.get("stocks", []))
        groups.setdefault(category, []).append(item)
    # 오늘 꼭 볼 3가지: the first item of each section, held stocks first.
    picks = [group[0] for key in icons.SECTION_ORDER for group in [groups.get(key, [])] if group][:3]
    top = "".join(f"<li><b>{_e(item['title'])}</b></li>" for item in picks)
    parts = ['<section class="page news"><h2>오늘의 기사</h2>',
             f'<div class="top3"><div class="legend-title">오늘 꼭 볼 {len(picks)}가지</div><ol>{top}</ol></div>']
    nav = " ".join(f'{icons.section_icon(key, 3.4)}{_e(key)} {len(groups[key])}' for key in icons.SECTION_ORDER
                   if groups.get(key))
    parts.append(f'<p class="news-nav">{nav}</p>')
    for key in icons.SECTION_ORDER + sorted(set(groups) - set(icons.SECTION_ORDER)):
        group = groups.get(key)
        if not group:
            continue
        parts.append(f'<h3 class="news-section">{icons.section_icon(key)}{_e(key)}</h3>')
        if key == MY_STOCKS:
            by_stock: Dict[str, List[Dict[str, Any]]] = {}
            for item in group:
                held = sorted(item.get("stocks") or ["기타"], key=lambda name: order.index(name) if name in order else 99)
                item = dict(item, stocks=held)
                by_stock.setdefault(held[0], []).append(item)
            for name in sorted(by_stock, key=lambda name: order.index(name) if name in order else 99):
                stock = next((stock for stock in note["stocks"] if stock["name"] == name), {"name": name})
                parts.append(f'<div class="news-stock">{_badge(stock, 4.4)}<b>{_e(name)}</b></div>')
                parts += [_news_entry(item, item["stocks"]) for item in by_stock[name]]
        else:
            parts += [_news_entry(item, []) for item in group]
    texts = [item["title"] for item in items] + [line for item in items for line in item["summary"]]
    parts.append('<p class="tiny">언론사 기사를 AI가 요약한 글입니다. 시장 설명용이며 판정에는 쓰지 않았습니다. '
                 "요약의 숫자는 기사 본문에 있는 것만 남겼습니다. 원문은 제목을 누르면 열립니다.</p>")
    parts.append(terms.box(texts, all_terms) + "</section>")
    return "".join(parts)


def _tracking_box(tracking: Dict[str, Any]) -> str:
    cards, untracked = tracking.get("cards") or [], tracking.get("untracked") or []
    if not cards and not untracked:
        return ""
    rows = [f'<li>{_e(card["label"])}: <b>{_e(card["value"])}</b> <span class="small">({_e(card["as_of"])} · '
            f'{_e(card["source"])} {_e(card["id"])})</span></li>' for card in cards]
    rows += [f'<li class="untracked">미추적: {_e(item.get("item", ""))} <span class="small">({_e(item.get("reason", ""))})</span></li>'
             for item in untracked]
    return '<div class="tracking"><h3>특별 추적</h3><ul>' + "".join(rows) + "</ul></div>"


def _stock_page(stock: Dict[str, Any], terms: _Terms, all_terms: List[Term], long_terms: List[Term]) -> str:
    head = []
    if stock.get("alert") == "big":
        head.append('<div class="pop-stock"><span class="pop-chip">큰일</span><span class="pop-line">오늘 이 종목은 꼭 읽기</span></div>')
    head += [f'<h2 class="stock-title">{_badge(stock, 7)}{_e(stock["name"])} '
             f'{_change_text(stock.get("change") or {})}</h2>']
    verdict = f'판정 {_verdict_tag(stock["verdict"], stock["confidence"])}'
    if stock["confidence"]:
        verdict += f" 확신 {_e(stock['confidence'])}"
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
        '<p class="small">판정 채점: 발송 뒤 처음 거래할 수 있는 시가부터 5·20거래일째 종가까지 종목 주가 수익률을 '
        "코스피 가격지수 수익률과 비교합니다. 배당은 넣지 않으며, 보류는 채점하지 않습니다.</p>"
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
    tone = (note.get("tone") or {}).get("level", "calm")
    if tone == "big":
        css = _pop_font_css() + css
    pages = [_summary_page(note)]
    long_terms = [Term(id=item["id"], term=item["term"], level="long", short=item["short"],
                       aliases=list(item.get("aliases") or [item["term"]]))
                  for item in glossary.get("long", [])]
    news_page = _news_page(note, terms, all_terms)
    if news_page:
        pages.append(news_page)
    pages += [_stock_page(stock, terms, all_terms, long_terms) for stock in note["stocks"]]
    pages += [_deep_page(item) for item in glossary.get("long", [])]
    pages.append(_sources_page(note))
    return (
        "<!DOCTYPE html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        f"<title>멀린 주식노트 {_e(note['trade_date'])}</title><style>{css}</style></head>"
        f'<body class="tone-{_e(tone)}">{"".join(pages)}</body></html>'
    )
