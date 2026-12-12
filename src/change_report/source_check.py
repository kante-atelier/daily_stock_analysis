# -*- coding: utf-8 -*-
"""Code-side source check: the AI picks cards, this module inserts the numbers.

A statement is a text with ``{E7}`` placeholders plus direction claims. It is
kept only if every placeholder is a real card of this stock (or of the market),
the AI wrote no digits itself, each claimed direction matches the card's sign,
and no card is dated after the information cutoff.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Set

from .collector import EvidenceDeck
from .formatting import format_inline
from .models import EvidenceCard

PLACEHOLDER_RE = re.compile(r"\{(E\d+)\}")
_DIGIT_RE = re.compile(r"\d")
_FLAT_BAND = {"PCT": 0.3, "PCT_POINT": 0.05}
DIRECTIONS = ("up", "down", "flat", "none")


@dataclass
class CheckedStatement:
    raw: str
    text: str  # rendered with numbers inserted (meaningful only when ok)
    cards: List[str] = field(default_factory=list)
    ok: bool = True
    problems: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"raw": self.raw, "text": self.text, "cards": self.cards, "ok": self.ok, "problems": self.problems}


def card_direction(card: EvidenceCard) -> Optional[str]:
    """Direction a card can support, or None when it carries no direction."""
    if card.value is None or card.unit == "EVENT":
        return None
    value = float(card.value)
    if card.unit == "RATIO":
        return "up" if value > 1.0 else ("down" if value < 1.0 else "flat")
    if not card.signed:
        return None
    if abs(value) <= _FLAT_BAND.get(card.unit, 0.0):
        return "flat"
    return "up" if value > 0 else "down"


def _direction_ok(claimed: str, card: EvidenceCard) -> bool:
    actual = card_direction(card)
    if claimed == "none":
        return True
    if actual is None:
        return False
    if claimed == "flat":
        return actual == "flat"
    # A tiny move may be described as flat or by its sign, never by the opposite sign.
    value = float(card.value or 0.0)
    baseline = 1.0 if card.unit == "RATIO" else 0.0
    return (value > baseline) if claimed == "up" else (value < baseline)


def check_statement(
    statement: Dict[str, Any],
    deck: EvidenceDeck,
    allowed_owners: Set[str],
    cutoff_day: date,
    *,
    require_card: bool = True,
) -> CheckedStatement:
    raw = str(statement.get("text", "")).strip()
    card_ids = list(dict.fromkeys(PLACEHOLDER_RE.findall(raw)))
    problems: List[str] = []
    if not raw:
        problems.append("빈 문장")
    if _DIGIT_RE.search(PLACEHOLDER_RE.sub("", raw)):
        problems.append("AI가 숫자를 직접 씀")
    if require_card and not card_ids:
        problems.append("근거 카드 없음")

    cards: Dict[str, EvidenceCard] = {}
    for card_id in card_ids:
        card = deck.get(card_id)
        if card is None:
            problems.append(f"{card_id}: 없는 카드")
            continue
        if card.security not in allowed_owners:
            problems.append(f"{card_id}: 다른 회사의 카드")
        if card.as_of and card.as_of > cutoff_day.isoformat():
            problems.append(f"{card_id}: 기준일이 정보 마감 이후")
        if card.published_at[:10] > cutoff_day.isoformat() and card.published_precision != "unknown":
            problems.append(f"{card_id}: 공표가 정보 마감 이후")
        cards[card_id] = card

    for claim in statement.get("claims") or []:
        card_id = str(claim.get("card", "")).strip().strip("{}")
        direction = str(claim.get("direction", "none"))
        if card_id not in cards:
            if card_id not in card_ids:
                problems.append(f"{card_id}: 문장에 없는 카드를 주장에 사용")
            continue
        if direction not in DIRECTIONS or not _direction_ok(direction, cards[card_id]):
            problems.append(f"{card_id}: 방향({direction})이 카드 값과 불일치")

    text = raw
    if not problems:
        text = PLACEHOLDER_RE.sub(lambda match: format_inline(cards[match.group(1)]), raw)
    return CheckedStatement(raw=raw, text=text, cards=card_ids, ok=not problems, problems=problems)


def check_all(
    statements: Iterable[Dict[str, Any]],
    deck: EvidenceDeck,
    allowed_owners: Set[str],
    cutoff_day: date,
    *,
    require_card: bool = True,
) -> List[CheckedStatement]:
    return [
        check_statement(item, deck, allowed_owners, cutoff_day, require_card=require_card)
        for item in statements or []
        if isinstance(item, dict)
    ]


def valid_cards(statements: Iterable[CheckedStatement]) -> Set[str]:
    cards: Set[str] = set()
    for statement in statements:
        if statement.ok:
            cards.update(statement.cards)
    return cards
