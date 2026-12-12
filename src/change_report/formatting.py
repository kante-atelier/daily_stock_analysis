# -*- coding: utf-8 -*-
"""Turn card values into display text. The only place numbers are rendered.

Rounding happens here, once, at display time.
"""

from __future__ import annotations

from .models import EvidenceCard


def _sign(value: float, signed: bool) -> str:
    if not signed:
        return ""
    return "+" if value > 0 else ("-" if value < 0 else "")


def format_value(card: EvidenceCard) -> str:
    """Render the bare value of a card (no label)."""
    if card.unit == "EVENT":
        return f"「{card.text}」"
    if card.value is None:
        return "값 없음"
    value = float(card.value)
    sign = _sign(value, card.signed)
    mag = abs(value) if card.signed else value
    if card.unit == "KRW":
        return f"{sign}{mag:,.0f}원"
    if card.unit == "PT":
        return f"{sign}{mag:,.2f}"
    if card.unit == "PCT":
        return f"{sign}{mag:.2f}%"
    if card.unit == "PCT_POINT":
        return f"{sign}{mag:.2f}%p"
    if card.unit == "SHARES":
        return f"{sign}{mag:,.0f}주"
    if card.unit == "RATIO":
        return f"{mag:.1f}배"
    if card.unit == "USD_PER_BBL":
        return f"{sign}{mag:,.2f}달러/배럴"
    if card.unit == "USD_PER_GAL":
        return f"{sign}{mag:,.3f}달러/갤런"
    if card.unit == "USD_100M":
        return f"{sign}{mag:,.1f}억 달러"
    if card.unit == "TON_10K":
        return f"{sign}{mag:,.1f}만 톤"
    if card.unit == "INDEX":
        return f"{sign}{mag:,.1f}"
    if card.unit == "KRW_PER_USD":
        return f"{sign}{mag:,.1f}원"
    return f"{sign}{mag:,.2f}"


def format_inline(card: EvidenceCard) -> str:
    """Value as inserted into an AI sentence, tagged with its card id."""
    return f"{format_value(card)}[{card.card_id}]"


def format_evidence_line(card: EvidenceCard) -> str:
    """One line of the evidence list: id, label, value, as-of, source."""
    parts = [f"{card.card_id} {card.label}: {format_value(card)}"]
    meta = [f"기준 {card.as_of}"]
    if card.published_at:
        if card.published_precision == "time":
            meta.append(f"공표 {card.published_at}")
        elif card.published_precision == "date":
            meta.append(f"공표일 {card.published_at}(시각 미제공)")
        elif card.published_precision == "first_seen":
            meta.append(f"멀린 처음 확인 {card.published_at}(공표 날짜 미제공)")
        elif card.published_precision == "session_close":
            meta.append(f"장 마감 {card.published_at}")
    source = card.source + (f"←{card.origin}" if card.origin else "")
    meta.append(f"출처 {source}")
    if card.kind == "derived":
        meta.append(f"계산 {card.formula} (재료 {', '.join(card.inputs)})")
    if card.revision_of:
        meta.append(f"정정 대상 {card.revision_of}")
    if card.note:
        meta.append(card.note)
    return parts[0] + " · " + " · ".join(meta)
