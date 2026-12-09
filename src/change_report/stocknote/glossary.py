# -*- coding: utf-8 -*-
"""Explain the terms that actually appear in the day's note.

Rule (set by the owner): no fixed "concept of the day" and no quiz. Easy or
abbreviated terms get one short line; a hard concept that the day's market
cannot be understood without gets a longer explanation with a chart. Each term
is explained once per note, however many times it appears.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

GLOSSARY_PATH = Path(__file__).with_name("glossary_ko.json")
STATUSES = ("draft", "source_checked", "checked")
STATUS_LABEL = {"draft": "검토 전 초안", "source_checked": "원문 확인", "checked": "검증 완료"}


@dataclass
class Term:
    id: str
    term: str
    level: str  # short | long
    short: str
    aliases: List[str] = field(default_factory=list)
    long: List[str] = field(default_factory=list)
    chart: str = ""
    status: str = "draft"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id, "term": self.term, "level": self.level, "short": self.short, "aliases": list(self.aliases),
            "long": list(self.long), "chart": self.chart, "status": self.status,
        }


def load_glossary(path: Optional[Path] = None) -> List[Term]:
    data = json.loads(Path(path or GLOSSARY_PATH).read_text(encoding="utf-8"))
    terms: List[Term] = []
    for raw in data.get("terms", []):
        level = raw.get("level", "short")
        status = raw.get("status", "draft")
        terms.append(
            Term(
                id=raw["id"], term=raw["term"], level=level if level in ("short", "long") else "short",
                short=raw.get("short", ""), aliases=list(raw.get("aliases") or [raw["term"]]),
                long=list(raw.get("long") or []), chart=raw.get("chart", ""),
                status=status if status in STATUSES else "draft",
            )
        )
    return terms


def _pattern(alias: str) -> "re.Pattern[str]":
    # Latin abbreviations must stand alone (PER must not match inside PERIOD).
    if re.fullmatch(r"[A-Za-z0-9/&\-]+", alias):
        return re.compile(rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])")
    if len(alias) <= 2:
        # Short Korean words hide inside longer ones ("시가" in "공시가"): require a word start.
        return re.compile(rf"(?<![가-힣]){re.escape(alias)}")
    return re.compile(re.escape(alias))


def find_terms(texts: Iterable[str], glossary: List[Term]) -> List[Term]:
    """Terms that appear in the texts, in order of first appearance."""
    joined = "\n".join(text for text in texts if text)
    hits = []
    for term in glossary:
        positions = [match.start() for alias in term.aliases for match in _pattern(alias).finditer(joined)]
        if positions:
            hits.append((min(positions), term))
    hits.sort(key=lambda item: item[0])
    return [term for _, term in hits]
