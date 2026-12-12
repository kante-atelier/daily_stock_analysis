# -*- coding: utf-8 -*-
"""Render the report as Telegram HTML messages. All numbers come from cards."""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from . import prompts
from .analysis import GAP, HOLD, StockAnalysis
from .collector import EvidenceDeck
from .formatting import format_evidence_line, format_inline
from .markets import STOCK_TOPICS, MarketSpec
from .models import STATUS_LABEL_KO, TOPIC_LABEL_KO, DataStatus, EvidenceCard, Security, Topic, market_key
from .telegram import MAX_CHARS

WEEKDAYS_KO = "월화수목금토일"
DISCLAIMER = "멀린의 예측은 기록되고 채점되어 다음 예측을 고치는 데 쓰입니다. 주문은 선장님이 직접 넣습니다."
_BAD_STATUS = (DataStatus.FETCH_FAILED, DataStatus.NO_PERMISSION, DataStatus.NOT_PUBLISHED)


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _bullets(items: List[str]) -> List[str]:
    return [f"• {_esc(item)}" for item in items]


def _find(cards: List[EvidenceCard], metric: str) -> Optional[EvidenceCard]:
    return next((card for card in cards if card.metric == metric), None)


def _quote_blocks(title: str, lines: List[str], limit: int = MAX_CHARS - 200) -> List[str]:
    """Collapsible evidence blocks, each small enough for one Telegram message."""
    blocks: List[str] = []
    current: List[str] = []
    size = 0
    for line in lines:
        if current and size + len(line) + 1 > limit:
            blocks.append(current)
            current, size = [], 0
        current.append(line[:limit])
        size += len(line) + 1
    if current:
        blocks.append(current)
    rendered = []
    for index, block in enumerate(blocks):
        head = title if index == 0 else f"{title} (계속)"
        rendered.append(f"<blockquote expandable><b>{_esc(head)}</b>\n" + "\n".join(block) + "</blockquote>")
    return rendered


def _evidence_line(card: EvidenceCard) -> str:
    line = _esc(format_evidence_line(card))
    if card.source_url and card.kind == "event":
        line += f' · <a href="{html.escape(card.source_url, quote=True)}">원문</a>'
    return line


def outlook_text(bucket: str) -> str:
    """Bucket name only. The fixed number behind each bucket (prompts.BUCKET_PROBABILITY) is a label, not
    a measured probability, so it is kept in the records and no longer printed (2026-12-12)."""
    if bucket not in prompts.BUCKET_PROBABILITY:
        return "판단 보류"
    return bucket


def status_tag(analysis: StockAnalysis) -> str:
    """Whether today's line is a new verdict, a carried one, a data gap or an AI outage."""
    if analysis.day_level == GAP:
        tag = "자료 누락(" + ", ".join(analysis.missing or ["시세"]) + ")"
        if analysis.carried_over:
            tag += f" · 이전 판정 유지(분석 {analysis.issue.get('issued_on', '')}, 만료 {analysis.issue.get('expires_on', '')})"
        return tag
    if analysis.carried_over:
        return (
            f"신규 판정 없음 · 마지막 분석 {analysis.issue.get('issued_on', '')}"
            f" · 만료 {analysis.issue.get('expires_on', '')}"
        )
    if analysis.ai_not_run:
        return "AI 분석 미실행"
    if analysis.method == "none":
        return "판정 없음"
    return "신규 판정" + (f" · 만료 {analysis.issue['expires_on']}" if analysis.issue.get("expires_on") else "")


def joker_line(opinion: Dict[str, Any]) -> str:
    status = opinion.get("status")
    if status == "not_run":
        return f"조커 미실행({opinion.get('reason', '')}) · 검토 사유: {opinion.get('trigger', '')}"
    if status != "done":
        return ""
    card, result = opinion.get("card_id", ""), opinion.get("result", "")
    where = f" · 원문 위치: {opinion['source_location']}" if opinion.get("source_location") else ""
    if result == "지지":
        text = f"조커 검토({card}): 원문이 주장을 뒷받침함. 이의 없음(확신도는 올리지 않음)"
    elif result == "반박" and opinion.get("quote_verified"):
        text = f"조커 검토({card}): 반박, 원문 대조 통과. 카드를 빼고 다시 계산함"
    elif result == "반박":
        text = f"조커 검토({card}): 반박했으나 원문 대조 미통과. 의견 갈림으로만 표시"
    else:
        text = f"조커 검토({card}): 원문만으로는 확인 불가"
    return f"{text}{where} · 검토 사유: {opinion.get('trigger', '')}"


def fact_lines(cards: List[EvidenceCard]) -> List[str]:
    """Plain facts written by code (used when the AI is unavailable)."""
    lines: List[str] = []
    close, change = _find(cards, "close"), _find(cards, "change_pct")
    if close and change:
        lines.append(f"종가 {format_inline(close)}, 전일 대비 {format_inline(change)}")
    ratio = _find(cards, "volume_ratio")
    if ratio:
        lines.append(f"거래량은 최근 20거래일 중앙값의 {format_inline(ratio)}")
    for card in cards:
        if card.kind == "event" and card.is_new:
            lines.append(f"{card.label}: {format_inline(card)}")
    return lines


def market_summary_lines(spec: MarketSpec, deck: EvidenceDeck) -> List[str]:
    """Index, FX and rates lines (numbers from cards), plus any data gaps. Plain text."""
    owner = market_key(spec.code)
    cards = deck.for_owner(owner)
    market_lines: List[str] = []
    index_close, index_change = _find(cards, "close"), _find(cards, "change_pct")
    if index_close and index_change:
        market_lines.append(f"{index_close.label.replace(' 정규장 종가', '')} {format_inline(index_close)} ({format_inline(index_change)})")
    for metric in ("usdkrw", "base_rate", "ktb_3y"):
        card = _find(cards, metric)
        if card is None:
            continue
        text = f"{card.label} {format_inline(card)}"
        change = _find(cards, f"{metric}_change")
        if change is not None and change.value:
            text += f" ({format_inline(change)})"
        market_lines.append(text)
    for topic in (Topic.INDEX, Topic.MACRO):
        result = deck.status(owner, topic)
        if result is not None and result.status != DataStatus.OK:
            detail = f": {result.detail}" if result.detail else ""
            market_lines.append(f"{TOPIC_LABEL_KO[topic]} {STATUS_LABEL_KO[result.status]}{detail}")
    return market_lines


def render_header(
    spec: MarketSpec,
    deck: EvidenceDeck,
    trade_date: date,
    cutoff: datetime,
    analyses: List[StockAnalysis],
    ops_notes: Optional[List[str]] = None,
    common_risk: Optional[Dict[str, Any]] = None,
) -> str:
    weekday = WEEKDAYS_KO[trade_date.weekday()]
    # A late (catch-up) report shows the date of the real information cutoff too.
    cutoff_format = "%H:%M" if cutoff.date() == trade_date else "%Y-%m-%d %H:%M"
    lines = [
        f"<b>🧙 멀린 · [{spec.code}] 변화 보고서 · {trade_date.isoformat()}({weekday})</b>",
        f"{_esc(spec.session_label)} · 정보 마감 {cutoff.strftime(cutoff_format)} {cutoff.tzname() or ''}".rstrip(),
        f"<i>{_esc(spec.session_note)}</i>",
        "",
        "<b>시장</b>",
    ]
    market_lines = market_summary_lines(spec, deck)
    lines += _bullets(market_lines)

    lines += ["", "<b>오늘의 판정</b>"]
    for analysis in analyses:
        mark = " ← 판정 바뀜" if analysis.flipped else ""
        confidence = f" (확신 {analysis.confidence})" if analysis.verdict != HOLD else ""
        lines.append(
            f"• {_esc(analysis.security.name)}: <b>{analysis.verdict}</b>{confidence}"
            f" · {_esc(status_tag(analysis))}{mark}"
        )
    flipped = [analysis.security.name for analysis in analyses if analysis.flipped]
    lines.append("판정이 바뀐 종목: " + (_esc(", ".join(flipped)) if flipped else "없음"))
    lines.append(
        "<i>판정은 보고서 발송 뒤 처음 거래할 수 있는 시가부터 5거래일·20거래일째 종가까지 종목 주가 수익률이 "
        "시장 지수(가격지수) 수익률보다 높을지를 봅니다. 배당은 넣지 않으며, 보류는 채점하지 않습니다.</i>"
    )
    if common_risk:
        if common_risk.get("status") == "done":
            lines += ["", f"<b>주간 공통 위험 점검(조커)</b>: {_esc(common_risk.get('common_risk', ''))}"]
            lines += _bullets(common_risk.get("summary") or [])
        else:
            lines += ["", f"<b>주간 공통 위험 점검(조커)</b>: 미실행({_esc(common_risk.get('reason', ''))})"]
    if ops_notes:
        lines += ["", "<b>운영 메모</b>"] + _bullets(list(ops_notes))
    lines += ["", f"<i>{DISCLAIMER}</i>"]
    return "\n".join(lines)


def render_stock(
    spec: MarketSpec,
    deck: EvidenceDeck,
    analysis: StockAnalysis,
    broadcast: Optional[str] = None,
) -> List[str]:
    security: Security = analysis.security
    cards = deck.for_owner(security.key)
    head = [f"<b>[{spec.code}] {_esc(security.name)} ({security.code})</b>"]
    verdict_line = f"판정: <b>{analysis.verdict}</b>"
    if analysis.verdict != HOLD:
        verdict_line += f" · 확신 {analysis.confidence}"
    verdict_line += f" · {_esc(status_tag(analysis))}"
    if analysis.previous_verdict and not analysis.carried_over:
        verdict_line += f" · 이전 {analysis.previous_verdict}"
    head.append(verdict_line)
    if analysis.outlook_20d:
        head.append(
            f"지수보다 나을 가능성: 5거래일 {outlook_text(analysis.outlook_5d)}"
            f" · 20거래일 {outlook_text(analysis.outlook_20d)}"
        )
    for note in analysis.adjustments:
        head.append(f"⚠️ {_esc(note)}")
    for note in analysis.fallbacks:
        head.append(f"⚙️ 대체 경로: {_esc(note)}")
    joker = joker_line(analysis.joker)
    if joker:
        head.append(f"🃏 {_esc(joker)}")

    body: List[str] = ["", "<b>오늘 달라진 사실</b>"]
    changes = [item.text for item in analysis.changes] or fact_lines(cards)
    body += _bullets(changes) if changes else ["• 확인된 변화 없음"]
    if analysis.hypotheses:
        body += ["", "<b>해석(가설)</b>"] + _bullets([item.text for item in analysis.hypotheses])
    if analysis.debate:
        debate = analysis.debate
        body += ["", f"<b>토론</b> ({_esc(analysis.debate_reason)})"]
        body += _bullets(
            [f"상승 측: {item.text}" for item in debate.get("bull", [])]
            + [f"하락 측: {item.text}" for item in debate.get("bear", [])]
            + [f"양쪽이 동의: {item.text}" for item in debate.get("agreed", [])]
            + [f"판단 근거: {item.text}" for item in debate.get("reasoning", [])]
        )
        if debate.get("stronger_side"):
            body.append(f"• 근거가 더 강했던 쪽: {_esc(debate['stronger_side'])}")
    if analysis.risks:
        body += ["", "<b>이 전망이 틀릴 수 있는 위험</b>"] + _bullets([item.text for item in analysis.risks])
    if analysis.counterpoints:
        body += ["", "<b>반대 근거(독립 검토)</b>"] + _bullets([item.text for item in analysis.counterpoints])
    if analysis.invalidation:
        body += ["", "<b>이 판정을 버려야 할 때</b>"] + _bullets([item.text for item in analysis.invalidation])

    status_bits = []
    for topic in STOCK_TOPICS:
        result = deck.status(security.key, topic)
        if result is None:
            continue
        bit = f"{TOPIC_LABEL_KO[topic]} {STATUS_LABEL_KO[result.status]}"
        if result.fallback_from:
            bit += f"({result.fallback_from} 실패, {result.provider}로 대체 수집)"
        if result.detail and result.status in _BAD_STATUS + (DataStatus.UNSUPPORTED,):
            bit += f"({result.detail})"
        elif result.detail and topic == Topic.SECTOR:
            bit += f"(일부 빠짐: {result.detail})"
        status_bits.append(bit)
    body += ["", "<b>자료 상태</b>", _esc(" · ".join(status_bits))]
    if analysis.dropped:
        body.append(f"출처 검사에서 삭제된 문장: {_esc(str(len(analysis.dropped)))}개")
    if broadcast:
        body += ["", "<b>참고: 방송 의견</b> (판정 확정 뒤에 붙인 자료이며 판정에 쓰이지 않았습니다)", _esc(broadcast)]

    main = "\n".join(head + body)
    evidence = _quote_blocks(
        "근거 카드", [_evidence_line(card) for card in cards + deck.for_owner(market_key(spec.code))]
    )
    messages: List[str] = []
    if evidence and len(main) + len(evidence[0]) + 2 <= MAX_CHARS:
        messages.append(main + "\n\n" + evidence[0])
        messages += evidence[1:]
    else:
        messages.append(main)
        messages += evidence
    return messages


def render_plain(messages: List[str]) -> str:
    """Console preview without HTML tags."""
    text = "\n\n".join(messages)
    return html.unescape(re.sub(r"<[^>]+>", "", text))
