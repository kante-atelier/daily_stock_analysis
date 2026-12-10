# -*- coding: utf-8 -*-
"""Hermes (the owner's local helper AI): simple jobs only, verdict weight zero.

- ``extract_cards``: finds figures in a filing body. A candidate becomes an
  evidence card only after the program finds its quote, its digits and its unit
  in the original text. Nothing the helper writes freely reaches the report.
- ``shadow_verdict``: an outlook recorded every day for later comparison. It is
  never shown to the main analysis and never changes a verdict.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from . import prompts
from .joker import normalize, quote_in_original
from .llm import KIND_UNAVAILABLE, LLMClient, LLMError, UsageLedger
from .models import EvidenceCard, Security

logger = logging.getLogger(__name__)

MAX_DOCS_PER_STOCK = 2
MAX_CANDIDATES = 5
MAX_ORIGINAL_CHARS = 30000
_UNITS = {
    "원": ("KRW", 1.0),
    "천원": ("KRW", 1e3),
    "백만원": ("KRW", 1e6),
    "억원": ("KRW", 1e8),
    "주": ("SHARES", 1.0),
    "%": ("PCT", 1.0),
}
_NUMBER_RE = re.compile(r"^\d{1,3}(,\d{3})*(\.\d+)?$|^\d+(\.\d+)?$")


def verify_candidate(candidate: Dict[str, Any], original: str) -> Optional[float]:
    """The value in display units' base (won, shares, percent), or None when any check fails."""
    label = str(candidate.get("label", "")).strip()
    value_text = str(candidate.get("value_text", "")).strip()
    unit = str(candidate.get("unit", ""))
    quote = str(candidate.get("quote", ""))
    if not label or len(label) > 40 or re.search(r"\d", label):
        return None
    if unit not in _UNITS or not _NUMBER_RE.match(value_text):
        return None
    # The digits must stand alone in the quote, not be a slice of a longer number.
    standalone = re.search(r"(?<![\d,.])" + re.escape(value_text) + r"(?![\d,]|\.\d)", quote)
    if not quote_in_original(quote, original) or not standalone:
        return None
    # The unit must be written in the quote itself or declared as the table unit.
    compact = normalize(original)
    if unit not in quote and f"단위:{unit}" not in compact and f"단위{unit}" not in compact:
        return None
    return float(value_text.replace(",", "")) * _UNITS[unit][1]


class HermesDesk:
    def __init__(self, llm: Optional[LLMClient], model: str, ledger: UsageLedger, off_reason: str = ""):
        self.llm, self.model, self.ledger = llm, model, ledger
        # Korean reason: set from the start when there is no client, or once a call fails.
        self.down = "" if llm is not None else (off_reason or "허비서 연결 꺼짐")

    def _ask(self, role: str, target: str, system: str, user: str, schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if self.llm is None or self.down:
            return None
        try:
            result = self.llm.complete_json(role=role, model=self.model, system=system, user=user, schema=schema)
        except LLMError as exc:
            logger.warning("Hermes call failed: role=%s kind=%s", role, exc.kind)
            if exc.kind != "other":
                # Unreachable / login / quota: stop asking in this run. A refused connection says
                # nothing about the helper itself, which may be running with its API server off.
                self.down = "접속 주소 응답 없음" if exc.kind == KIND_UNAVAILABLE else exc.reason_ko
            return None
        self.ledger.add(role, target, result)
        return result.data

    def extract_cards(self, security: Security, parent: EvidenceCard, original: str) -> List[EvidenceCard]:
        data = self._ask(
            "hermes_extract", security.key, prompts.HERMES_EXTRACT_SYSTEM,
            f"[공시 제목]\n{parent.text}\n\n[공시 원문]\n{original[:MAX_ORIGINAL_CHARS]}\n",
            prompts.HERMES_EXTRACT_SCHEMA,
        )
        cards: List[EvidenceCard] = []
        for index, candidate in enumerate((data or {}).get("candidates") or []):
            if len(cards) >= MAX_CANDIDATES or not isinstance(candidate, dict):
                break
            value = verify_candidate(candidate, original[:MAX_ORIGINAL_CHARS])
            if value is None:
                continue
            quote = " ".join(str(candidate["quote"]).split())[:80]
            cards.append(
                EvidenceCard(
                    security=security.key,
                    topic=parent.topic,
                    metric=f"extract:{parent.doc_id}:{index}",
                    label=f"{security.name} 공시 본문 · {str(candidate['label']).strip()}",
                    value=value,
                    unit=_UNITS[candidate["unit"]][0],
                    as_of=parent.as_of,
                    published_at=parent.published_at,
                    published_precision=parent.published_precision,
                    collected_at=parent.collected_at,
                    source=parent.source,
                    source_url=parent.source_url,
                    doc_id=parent.doc_id,
                    note=f"허비서 추출 · 원문 대조 통과 · 원문 구절 \"{quote}\"",
                )
            )
        return cards

    def shadow_verdict(self, security: Security, user_prompt: str) -> Dict[str, Any]:
        data = self._ask("hermes_shadow", security.key, prompts.SHADOW_SYSTEM, user_prompt, prompts.SHADOW_SCHEMA)
        if data is None:
            return {"status": "not_run", "reason": self.down or "응답 오류", "weight": 0}
        return {
            "status": "done",
            "weight": 0,
            "model": self.model,
            "outlook_5d": data.get("outlook_5d", ""),
            "outlook_20d": data.get("outlook_20d", ""),
        }


def momentum_baseline(stock_return_20d: Optional[float], index_return_20d: Optional[float]) -> Dict[str, Any]:
    """Rule-only comparison verdict: recent 20-session return against the index."""
    if stock_return_20d is None or index_return_20d is None:
        return {"status": "not_run", "reason": "수익률 카드 없음"}
    excess = stock_return_20d - index_return_20d
    verdict = "상승" if excess > 0 else ("하락" if excess < 0 else "중립")
    return {"status": "done", "rule": "return_20d - index_return_20d", "excess_pct_point": round(excess, 4),
            "verdict": verdict}
