# -*- coding: utf-8 -*-
"""Card reference tokens and the stray-number check.

Prose written by an AI may refer to numbers only through tokens:
``{E4}`` or ``{{E4}}`` (value with card tag) and ``{{E4.value}}`` (value only),
``{{E4.label}}``, ``{{E4.as_of}}``. Any digit left outside a token is a number
the AI typed itself, and the sentence is rejected.
"""

from __future__ import annotations

import re
from typing import Callable, List, Optional, Tuple

from ..formatting import format_inline, format_value
from ..models import EvidenceCard

TOKEN_RE = re.compile(r"\{\{\s*(E\d+)(?:\.(value|label|as_of|tagged))?\s*\}\}|\{(E\d+)\}")
_DIGIT_RE = re.compile(r"\d")
FIELDS = ("value", "label", "as_of", "tagged")


def token_ids(text: str) -> List[str]:
    return [match.group(1) or match.group(3) for match in TOKEN_RE.finditer(text or "")]


def stray_numbers(text: str) -> List[str]:
    """Digits outside tokens. Empty list = clean."""
    stripped = TOKEN_RE.sub(" ", text or "")
    return re.findall(r"\S*\d\S*", stripped) if _DIGIT_RE.search(stripped) else []


def resolve(text: str, lookup: Callable[[str], Optional[EvidenceCard]]) -> Tuple[str, List[str]]:
    """Replace tokens with card values. Returns (text, problems)."""
    problems: List[str] = []
    for item in stray_numbers(text):
        problems.append(f"AI가 직접 쓴 숫자: {item}")

    def replace(match: "re.Match[str]") -> str:
        card_id = match.group(1) or match.group(3)
        field = match.group(2) or "tagged"
        card = lookup(card_id)
        if card is None:
            problems.append(f"없는 카드: {card_id}")
            return match.group(0)
        if field == "value":
            return format_value(card)
        if field == "label":
            return card.label
        if field == "as_of":
            return card.as_of
        return format_inline(card)

    return TOKEN_RE.sub(replace, text or ""), problems
