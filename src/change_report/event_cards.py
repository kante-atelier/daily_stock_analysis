# -*- coding: utf-8 -*-
"""Explanation cards built by code after collection.

- Correction detail: a correction filing is already linked to the filing it
  corrects; here the "what changed" table of the correction is quoted verbatim
  from the original so amounts, periods and dates before/after are on a card.
- Financial background: figures of the latest periodic report, compared on one
  basis. New on the day the report is filed, background only afterwards.

No scoring rule is attached to any of these ("an order win is a plus" is not a
rule here): they are facts for the analysis to read.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List

from .collector import EvidenceDeck, fetch_original
from .markets import MarketSpec
from .models import EvidenceCard, Security

logger = logging.getLogger(__name__)

MAX_EXCERPT_CHARS = 500
_CORRECTION_MARKERS = ("정정사항", "정정 사항", "정정전", "정정 전")
# First words of the cover page / reporter block after the 정정사항 table.
_EXCERPT_END_RE = re.compile(r"귀중|※|보고자\s*:|보고의무발생일|생년월일|주소\s*\(")
STATE_KEY = "financial_background"


def correction_excerpt(original: str) -> str:
    """The before/after part of a correction filing, copied as written."""
    start = -1
    for marker in _CORRECTION_MARKERS:
        start = original.find(marker)
        if start >= 0:
            break
    if start < 0:
        return ""
    window = original[start:start + MAX_EXCERPT_CHARS * 2]
    # The 정정사항 table ends where the cover page starts. Stop there: the cover of an insider
    # ownership report carries the reporter's birth date and address (seen on real filings).
    ends = [found.start() for found in (_EXCERPT_END_RE.search(window, len(marker)),) if found]
    if ends:
        window = window[:ends[0]]
    return re.sub(r"\s+", " ", window).strip()[:MAX_EXCERPT_CHARS]


def add_correction_cards(spec: MarketSpec, deck: EvidenceDeck) -> None:
    for security in spec.securities:
        for parent in list(deck.for_owner(security.key)):
            is_correction = parent.kind == "event" and parent.is_new and parent.doc_id and (
                parent.revision_of or parent.label.endswith("정정")
            )
            if not is_correction or not parent.metric.startswith("disclosure:"):
                continue
            excerpt = correction_excerpt(fetch_original(spec, deck, parent))
            if not excerpt:
                continue
            deck.add_cards([
                EvidenceCard(
                    security=security.key,
                    topic=parent.topic,
                    metric=f"correction:{parent.doc_id}",
                    label=f"{security.name} 정정 내용(원문 발췌)",
                    unit="EVENT",
                    kind="event",
                    text=excerpt,
                    as_of=parent.as_of,
                    published_at=parent.published_at,
                    published_precision=parent.published_precision,
                    collected_at=parent.collected_at,
                    source=parent.source,
                    source_url=parent.source_url,
                    doc_id=parent.doc_id,
                    revision_of=parent.revision_of,
                    category=parent.category,
                    important=parent.important,
                    note="정정 공시 원문의 정정 전·후 부분을 그대로 옮김",
                )
            ])


def add_financial_background(spec: MarketSpec, deck: EvidenceDeck, state: Dict[str, Any]) -> None:
    """Fresh cards on the filing day; the stored ones, marked as background, on later days."""
    stored: Dict[str, List[Dict[str, Any]]] = state.setdefault(STATE_KEY, {})
    for security in spec.securities:
        fresh = _fresh_financials(spec, deck, security, state)
        if fresh:
            stored[security.key] = [card.to_dict() for card in fresh]
            deck.add_cards(fresh)
            continue
        background = []
        for item in stored.get(security.key, []):
            card = EvidenceCard(**{**item, "card_id": "", "is_new": False})
            if "배경" not in card.note:
                card.note = (card.note + " · " if card.note else "") + "배경 자료(새 변화로 세지 않음)"
            background.append(card)
        deck.add_cards(background)


def _fresh_financials(
    spec: MarketSpec, deck: EvidenceDeck, security: Security, state: Dict[str, Any]
) -> List[EvidenceCard]:
    for parent in deck.for_owner(security.key):
        if not (parent.kind == "event" and parent.is_new and parent.category == "정기보고서"):
            continue
        for provider in spec.providers:
            if provider.name != parent.source:
                continue
            try:
                cards = provider.financial_cards(security, parent, state)
            except Exception as exc:  # a provider bug must not kill the report
                logger.warning("Financial background lookup crashed: %s", type(exc).__name__)
                cards = []
            if cards:
                return cards
    return []
