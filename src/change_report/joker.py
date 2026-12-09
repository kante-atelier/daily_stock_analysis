# -*- coding: utf-8 -*-
"""The joker: a second AI that checks a claim against the original text.

It never gives an investment opinion that can move a verdict. It answers one
question about one card ("does the original prove this claim?"), and only a
refutation whose quote is found in the original removes that card, after which
the normal rules are applied again. Calls are rationed by a small ledger.

Also here: the weekly blind audit (an independent outlook recorded for the
scorecard, never shown to or used by the main analysis) and the end-of-week
common-risk check across the watchlist.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import prompts
from .collector import EvidenceDeck, fetch_original
from .formatting import format_evidence_line
from .llm import LLMClient, LLMError, UsageLedger
from .markets import MarketSpec
from .models import EvidenceCard, Security, market_key
from .source_check import check_all

logger = logging.getLogger(__name__)

EVENT, AUDIT, COMMON_RISK = "event", "audit", "common_risk"
MAX_ORIGINAL_CHARS = 40000
MIN_QUOTE_CHARS = 8
_SPACE_RE = re.compile(r"\s+")


def normalize(text: str) -> str:
    return _SPACE_RE.sub("", text or "")


def quote_in_original(quote: str, original: str) -> bool:
    """True when the quote really is in the original (whitespace ignored)."""
    needle = normalize(quote)
    return len(needle) >= MIN_QUOTE_CHARS and needle in normalize(original)


def week_key(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


class JokerBudget:
    """Call ledger: at most N per day and M per week, failed calls included.

    One weekly slot is kept for the blind audit and one for the common-risk
    check, so event checks cannot use up the whole week.
    """

    def __init__(self, path: Path, max_per_day: int, max_per_week: int):
        self._path = Path(path)
        self.max_per_day, self.max_per_week = max_per_day, max_per_week

    def _load(self) -> List[Dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def used(self, day: date, kind: str = "") -> Tuple[int, int]:
        """(calls today, calls this week), optionally for one kind only."""
        rows = [row for row in self._load() if not kind or row.get("kind") == kind]
        today = sum(1 for row in rows if row.get("date") == day.isoformat())
        week = sum(1 for row in rows if row.get("week") == week_key(day))
        return today, week

    def refusal(self, kind: str, day: date) -> str:
        """Empty string when a call of this kind is allowed, else the Korean reason."""
        today, week = self.used(day)
        if today >= self.max_per_day:
            return "하루 상한 도달"
        if week >= self.max_per_week:
            return "주간 상한 도달"
        if kind == EVENT:
            reserved = sum(1 for other in (AUDIT, COMMON_RISK) if self.used(day, other)[1] == 0)
            if week >= self.max_per_week - reserved:
                return "주간 상한 도달(감사·공통 위험 점검 몫 제외)"
        elif self.used(day, kind)[1] > 0:
            return "이번 주에 이미 실행"
        return ""

    def record(self, kind: str, day: date, target: str, ok: bool) -> None:
        rows = self._load()
        rows.append({"date": day.isoformat(), "week": week_key(day), "kind": kind, "target": target, "ok": ok})
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows[-400:], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self._path)


def _independent_sources(cards: List[EvidenceCard]) -> int:
    return len({card.doc_id or f"{card.source}|{card.topic}" for card in cards})


def pick_trigger(analysis: Any, deck: EvidenceDeck) -> Tuple[str, str]:
    """(reason, card id) for the one card worth a joker check today, in priority order."""
    keys = [deck.get(card_id) for card_id in analysis.key_cards]
    keys = [card for card in keys if card is not None]
    event_keys = [card for card in keys if card.kind == "event"]
    if analysis.flipped and event_keys:
        return "판정 뒤집힘이 공시 해석에 달림", event_keys[0].card_id
    cited = {card_id for item in analysis.changes + analysis.hypotheses + analysis.risks for card_id in item.cards}
    for card in deck.for_owner(analysis.security.key):
        if card.kind == "event" and card.is_new and card.important and card.revision_of and card.card_id in cited:
            return "중요 정정공시", card.card_id
    strong = analysis.confidence == "높음" or analysis.outlook_20d in ("매우 높음", "매우 낮음")
    if analysis.verdict in ("상승", "하락") and strong and keys and _independent_sources(keys) == 1:
        return "강한 결론이 독립 출처 한 곳에 의존", keys[0].card_id
    return "", ""


class JokerDesk:
    def __init__(
        self,
        spec: MarketSpec,
        llm: Optional[LLMClient],
        model: str,
        budget: JokerBudget,
        ledger: UsageLedger,
        unavailable_reason: str = "",
    ):
        self.spec, self.llm, self.model, self.budget, self.ledger = spec, llm, model, budget, ledger
        self.unavailable_reason = unavailable_reason or "조커 연결 없음"

    def _original(self, deck: EvidenceDeck, card: EvidenceCard) -> Tuple[str, str]:
        """(text, kind). kind: document | card | missing."""
        if card.kind == "event" and card.doc_id:
            text = fetch_original(self.spec, deck, card)
            return (text[:MAX_ORIGINAL_CHARS], "document") if text else ("", "missing")
        return format_evidence_line(card), "card"

    def _ask(self, kind: str, day: date, target: str, role: str, system: str, user: str, schema: Dict[str, Any]):
        """One rationed call. Returns (data, model, '') or (None, '', Korean reason)."""
        if self.llm is None:
            return None, "", self.unavailable_reason
        refusal = self.budget.refusal(kind, day)
        if refusal:
            return None, "", refusal
        try:
            result = self.llm.complete_json(role=role, model=self.model, system=system, user=user, schema=schema)
        except LLMError as exc:
            self.budget.record(kind, day, target, ok=False)
            logger.warning("Joker call failed: role=%s kind=%s", role, exc.kind)
            return None, "", exc.reason_ko
        self.budget.record(kind, day, target, ok=True)
        self.ledger.add(role, target, result)
        return result.data, result.model, ""

    # -- event check: does the original prove the claim? -----------------------
    def review(self, analysis: Any, deck: EvidenceDeck, trade_date: date) -> Dict[str, Any]:
        reason, card_id = pick_trigger(analysis, deck)
        if not reason:
            return {"status": "not_needed"}
        card = deck.get(card_id)
        opinion: Dict[str, Any] = {"status": "not_run", "trigger": reason, "card_id": card_id, "sample_source": EVENT}
        original, kind = self._original(deck, card)
        if kind == "missing":
            opinion["reason"] = "원문 조회 실패"
            return opinion
        claims = [
            item for item in analysis.changes + analysis.hypotheses + analysis.risks if card_id in item.cards
        ]
        if not claims:
            return {"status": "not_needed"}
        numbered = "\n".join(f"{index}. {item.text}" for index, item in enumerate(claims, start=1))
        user = (
            f"[검증할 카드]\n{format_evidence_line(card)}\n\n[이 카드를 근거로 한 주장]\n{numbered}\n\n"
            f"[원문]\n{original}\n"
        )
        data, model, failure = self._ask(
            EVENT, trade_date, analysis.security.key, "joker_verify", prompts.JOKER_VERIFY_SYSTEM, user,
            prompts.JOKER_VERIFY_SCHEMA,
        )
        if data is None:
            opinion["reason"] = failure
            return opinion
        quote = str(data.get("quote", ""))
        opinion.update(
            status="done",
            model=model,
            result=data.get("result", "확인불가"),
            quote=quote[:300],
            quote_verified=kind == "document" and quote_in_original(quote, original),
            source_location=str(data.get("source_location", ""))[:120],
            affected_claim=str(data.get("affected_claim", ""))[:40],
            original_kind=kind,
        )
        return opinion

    # -- weekly blind audit ------------------------------------------------------
    def audit_target(self, trade_date: date, securities: List[Security]) -> Optional[Security]:
        """The stock for this week's blind audit, or None when today is not the day.

        The day of the week and the stock are drawn from a hash of the week, so
        the choice does not depend on what happened to any stock.
        """
        if not securities:
            return None
        digest = int(hashlib.sha256(week_key(trade_date).encode("utf-8")).hexdigest(), 16)
        if trade_date.weekday() < digest % 5:
            return None
        return securities[(digest // 5) % len(securities)]

    def blind_audit(self, security: Security, user_prompt: str, trade_date: date) -> Dict[str, Any]:
        """Independent outlook from the cards alone. Recorded, never used for the verdict."""
        data, model, failure = self._ask(
            AUDIT, trade_date, security.key, "joker_audit", prompts.SHADOW_SYSTEM, user_prompt, prompts.SHADOW_SCHEMA
        )
        if data is None:
            return {"status": "not_run", "reason": failure, "sample_source": "random"}
        return {
            "status": "done",
            "sample_source": "random",
            "model": model,
            "outlook_5d": data.get("outlook_5d", ""),
            "outlook_20d": data.get("outlook_20d", ""),
            "key_cards": [str(card).strip("{} ") for card in data.get("key_cards") or []],
        }

    # -- end-of-week common risk --------------------------------------------------
    def common_risk(self, analyses: List[Any], deck: EvidenceDeck, trade_date: date) -> Dict[str, Any]:
        lines = []
        for analysis in analyses:
            cards = [deck.get(card_id) for card_id in analysis.key_cards]
            card_lines = "\n".join(f"  {format_evidence_line(card)}" for card in cards if card is not None)
            lines.append(
                f"- {analysis.security.name}: {analysis.verdict}"
                + (f" (스무 거래일 전망 {analysis.outlook_20d})" if analysis.outlook_20d else "")
                + (f"\n{card_lines}" if card_lines else "\n  (핵심 카드 없음)")
            )
        market_cards = "\n".join(
            f"  {format_evidence_line(card)}" for card in deck.for_owner(market_key(self.spec.code))
        )
        user = "[관심 종목의 현재 판정과 핵심 카드]\n" + "\n".join(lines) + f"\n\n[시장 공통 카드]\n{market_cards}\n"
        data, model, failure = self._ask(
            COMMON_RISK, trade_date, market_key(self.spec.code), "joker_common_risk", prompts.COMMON_RISK_SYSTEM,
            user, prompts.COMMON_RISK_SCHEMA,
        )
        if data is None:
            return {"status": "not_run", "reason": failure}
        owners = {analysis.security.key for analysis in analyses} | {market_key(self.spec.code)}
        summary = check_all(data.get("summary"), deck, owners, trade_date)
        return {
            "status": "done",
            "model": model,
            "common_risk": data.get("common_risk", "확인불가"),
            "shared_cards": [str(card).strip("{} ") for card in data.get("shared_cards") or []],
            "summary": [item.text for item in summary if item.ok][:2],
        }
