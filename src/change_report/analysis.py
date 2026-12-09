# -*- coding: utf-8 -*-
"""Per-stock analysis: analyst -> independent review -> (conditional debate)
-> code-side source check -> final verdict with downgrade / hold rules."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional, Set

from . import prompts
from .collector import EvidenceDeck
from .formatting import format_value
from .llm import LLMClient, LLMError, UsageLedger
from .markets import STOCK_TOPICS, MarketSpec
from .models import STATUS_LABEL_KO, TOPIC_LABEL_KO, DataStatus, EvidenceCard, Security, Topic, market_key
from .settings import Settings
from .source_check import CheckedStatement, card_direction, check_all, valid_cards

logger = logging.getLogger(__name__)

HOLD, NEUTRAL, BULL, BEAR = "보류", "중립", "강세", "약세"
_DIRECTION_KO = {"up": "up(오름/많음)", "down": "down(내림/적음)", "flat": "flat(거의 그대로)", None: "없음"}
MAX_DEBATE_POINTS = 3
MAX_REBUTTALS = 1


@dataclass
class StockAnalysis:
    security: Security
    verdict: str = HOLD
    confidence: str = "낮음"
    method: str = "none"  # ai | ai+debate | facts_only | failed
    proposed_verdict: str = ""
    proposed_confidence: str = ""
    reviewer_lean: str = ""
    key_cards: List[str] = field(default_factory=list)
    adjustments: List[str] = field(default_factory=list)  # why the verdict was changed by code
    changes: List[CheckedStatement] = field(default_factory=list)
    hypotheses: List[CheckedStatement] = field(default_factory=list)
    counterpoints: List[CheckedStatement] = field(default_factory=list)
    invalidation: List[CheckedStatement] = field(default_factory=list)
    debate: Dict[str, Any] = field(default_factory=dict)
    dropped: List[CheckedStatement] = field(default_factory=list)
    previous_verdict: str = ""
    debate_reason: str = ""

    @property
    def flipped(self) -> bool:
        return bool(self.previous_verdict) and self.previous_verdict != self.verdict


def _lower(confidence: str) -> str:
    order = list(prompts.CONFIDENCES)
    return order[max(0, order.index(confidence) - 1)] if confidence in order else "낮음"


def card_table(cards: List[EvidenceCard]) -> str:
    lines = []
    for card in cards:
        flags = []
        if card.kind == "event":
            flags.append("새 공시" if card.is_new else "기존")
        elif not card.is_new:
            flags.append("참고용 과거 값")
        if card.revision_of:
            flags.append(f"정정(원 공시 {card.revision_of})")
        if card.stage:
            flags.append(f"단계: {card.stage}")
        if card.important:
            flags.append("중요")
        lines.append(
            f"{card.card_id} | {card.label} | {format_value(card)} | 기준 {card.as_of}"
            f" | 출처 {card.source} | 방향: {_DIRECTION_KO[card_direction(card)]}"
            + (f" | {', '.join(flags)}" if flags else "")
        )
    return "\n".join(lines) if lines else "(카드 없음)"


def status_table(spec: MarketSpec, deck: EvidenceDeck, owner: str) -> str:
    lines = []
    for topic in STOCK_TOPICS:
        result = deck.status(owner, topic)
        if result is None:
            continue
        line = f"- {TOPIC_LABEL_KO[topic]}: {STATUS_LABEL_KO[result.status]}"
        if result.detail:
            line += f" ({result.detail})"
        lines.append(line)
    return "\n".join(lines)


def build_user_prompt(spec: MarketSpec, deck: EvidenceDeck, security: Security, trade_date: date) -> str:
    return (
        f"종목: {security.name} ({security.key})\n"
        f"보고서 기준: {trade_date.isoformat()} {spec.session_label}\n\n"
        f"[이 종목의 근거 카드]\n{card_table(deck.for_owner(security.key))}\n\n"
        f"[시장 공통 카드]\n{card_table(deck.for_owner(market_key(spec.code)))}\n\n"
        f"[자료 상태]\n{status_table(spec, deck, security.key)}\n"
    )


class StockAnalyzer:
    def __init__(self, spec: MarketSpec, settings: Settings, llm: Optional[LLMClient], ledger: UsageLedger):
        self.spec = spec
        self.settings = settings
        self.llm = llm
        self.ledger = ledger
        self.debates_used = 0

    # -- helpers -------------------------------------------------------------
    def _call(self, role: str, model: str, system: str, user: str, schema: Dict[str, Any], security: Security):
        assert self.llm is not None
        result = self.llm.complete_json(role=role, model=model, system=system, user=user, schema=schema)
        self.ledger.add(role, security.key, result)
        return result.data

    def _check(self, statements, deck, security, cutoff_day, require_card=True) -> List[CheckedStatement]:
        owners: Set[str] = {security.key, market_key(self.spec.code)}
        return check_all(statements, deck, owners, cutoff_day, require_card=require_card)

    # -- main ----------------------------------------------------------------
    def analyze(
        self, security: Security, deck: EvidenceDeck, trade_date: date, previous_verdict: str = ""
    ) -> StockAnalysis:
        analysis = StockAnalysis(security=security, previous_verdict=previous_verdict)
        if self.llm is None:
            analysis.method = "facts_only"
            analysis.adjustments.append("AI를 쓸 수 없는 상태(로그인·설정 확인 필요): 사실 목록만 제공")
            return analysis
        user = build_user_prompt(self.spec, deck, security, trade_date)
        try:
            draft = self._call(
                "analyst", self.settings.analysis_model, prompts.ANALYST_SYSTEM, user, prompts.ANALYST_SCHEMA, security
            )
            review = self._call(
                "reviewer", self.settings.review_model, prompts.REVIEWER_SYSTEM, user, prompts.REVIEWER_SCHEMA, security
            )
        except LLMError as exc:
            logger.warning("Analysis failed for %s: %s", security.key, exc)
            analysis.method = "failed"
            analysis.adjustments.append(f"AI 분석 실패({exc}): 판정 보류")
            return analysis

        analysis.method = "ai"
        analysis.proposed_verdict = draft.get("verdict", HOLD)
        analysis.proposed_confidence = draft.get("confidence", "낮음")
        analysis.reviewer_lean = review.get("lean", "")
        analysis.changes = self._check(draft.get("changes"), deck, security, trade_date)
        analysis.hypotheses = self._check(draft.get("hypotheses"), deck, security, trade_date)
        against_bull = self._check(review.get("against_bull"), deck, security, trade_date)
        against_bear = self._check(review.get("against_bear"), deck, security, trade_date)
        verdict, confidence = analysis.proposed_verdict, analysis.proposed_confidence
        key_cards = [str(card).strip().strip("{}") for card in draft.get("key_cards") or []]
        invalidation_raw = draft.get("invalidation") or []
        supporting = analysis.changes + analysis.hypotheses

        reason = self._debate_reason(security, deck, verdict, analysis.reviewer_lean, previous_verdict)
        if reason:
            try:
                judged = self._debate(security, deck, trade_date, user, analysis)
            except LLMError as exc:
                logger.warning("Debate failed for %s: %s", security.key, exc)
                analysis.adjustments.append(f"토론 실패({exc}): 분석·검토 결과만 사용")
            else:
                analysis.method = "ai+debate"
                analysis.debate_reason = reason
                verdict, confidence = judged["verdict"], judged["confidence"]
                key_cards = judged["key_cards"]
                invalidation_raw = judged["invalidation"]
                supporting = supporting + judged["statements"]

        analysis.invalidation = self._check(
            [{"text": text, "claims": []} for text in invalidation_raw], deck, security, trade_date, require_card=False
        )
        self._finalize(analysis, deck, verdict, confidence, key_cards, supporting, against_bull, against_bear)
        return analysis

    # -- final verdict rules (code, not AI) ----------------------------------
    def _finalize(self, analysis, deck, verdict, confidence, key_cards, supporting, against_bull, against_bear):
        security = analysis.security
        usable = valid_cards(supporting)
        valid_keys = [card for card in key_cards if card in usable]
        lost_keys = [card for card in key_cards if card not in usable]

        if verdict in (BULL, BEAR):
            if not valid_keys:
                analysis.adjustments.append(
                    f"핵심 근거가 출처 검사를 통과하지 못해 판정을 {verdict}에서 보류로 변경"
                )
                verdict, confidence = HOLD, "낮음"
            elif lost_keys:
                analysis.adjustments.append(f"핵심 근거 일부 탈락({', '.join(lost_keys)}): 확신도를 한 단계 낮춤")
                confidence = _lower(confidence)

        if analysis.method == "ai" and verdict in (BULL, BEAR) and analysis.reviewer_lean:
            opposite = {BULL: BEAR, BEAR: BULL}[verdict]
            if analysis.reviewer_lean == opposite:
                analysis.adjustments.append(
                    f"분석({verdict})과 독립 검토({analysis.reviewer_lean})가 정반대: 중립으로 낮춤"
                )
                verdict, confidence = NEUTRAL, "낮음"
            elif analysis.reviewer_lean != verdict:
                analysis.adjustments.append(
                    f"독립 검토는 {analysis.reviewer_lean}: 확신도를 한 단계 낮춤"
                )
                confidence = _lower(confidence)

        price = deck.status(security.key, Topic.PRICE)
        alert = deck.status(security.key, Topic.MARKET_ALERT)
        if price is None or price.status != DataStatus.OK:
            analysis.adjustments.append("오늘 시세를 확인하지 못해 판정 보류")
            verdict, confidence = HOLD, "낮음"
        if alert is not None and alert.status == DataStatus.OK:
            analysis.adjustments.append("거래정지·시장경보 지정 종목: 판정 보류")
            verdict, confidence = HOLD, "낮음"
        elif alert is not None and alert.status == DataStatus.FETCH_FAILED and verdict != HOLD:
            analysis.adjustments.append("거래정지·시장경보 여부를 확인하지 못함: 확신도 낮음으로 제한")
            confidence = "낮음"

        if verdict == BULL:
            counter = against_bull
        elif verdict == BEAR:
            counter = against_bear
        else:
            counter = against_bull[:1] + against_bear[:1]
        analysis.counterpoints = [item for item in counter if item.ok]
        everything = (
            analysis.changes + analysis.hypotheses + against_bull + against_bear + analysis.invalidation
            + analysis.debate.get("all_statements", [])
        )
        analysis.dropped = [item for item in everything if not item.ok]
        analysis.changes = [item for item in analysis.changes if item.ok]
        analysis.hypotheses = [item for item in analysis.hypotheses if item.ok]
        analysis.invalidation = [item for item in analysis.invalidation if item.ok]
        analysis.verdict, analysis.confidence, analysis.key_cards = verdict, confidence, valid_keys

    # -- conditional debate --------------------------------------------------
    def _debate_reason(self, security, deck, verdict, reviewer_lean, previous_verdict) -> str:
        mode = self.settings.debate_mode
        if mode == "off":
            return ""
        if mode == "all":
            return "전 종목 토론 설정"
        if self.debates_used >= self.settings.max_debates_per_day:
            return ""
        important = [card for card in deck.for_owner(security.key) if card.important and card.is_new]
        if important:
            return f"중요 공시·경보({important[0].category})"
        if {verdict, reviewer_lean} == {BULL, BEAR}:
            return "분석과 독립 검토가 정반대"
        if previous_verdict in (BULL, BEAR) and verdict in (BULL, BEAR) and previous_verdict != verdict:
            return "판정이 전일과 뒤집힘"
        return ""

    def _debate(self, security, deck, trade_date, user, analysis) -> Dict[str, Any]:
        self.debates_used += 1
        model = self.settings.debate_model
        all_statements: List[CheckedStatement] = []
        sides = (("bull", prompts.BULL_SYSTEM), ("bear", prompts.BEAR_SYSTEM))

        def render(items: List[CheckedStatement]) -> str:
            kept = [item for item in items if item.ok]
            return "\n".join(f"- {item.raw}" for item in kept) if kept else "(없음)"

        points: Dict[str, List[CheckedStatement]] = {}
        for side, system in sides:
            data = self._call(f"debate_{side}_r1", model, system, user, prompts.DEBATER_SCHEMA, security)
            points[side] = self._check((data.get("points") or [])[:MAX_DEBATE_POINTS], deck, security, trade_date)
            all_statements += points[side]

        rebuttals: Dict[str, List[CheckedStatement]] = {}
        for (side, system), other in zip(sides, ("bear", "bull")):
            prompt = (
                f"{user}\n[상대({'약세' if other == 'bear' else '강세'} 담당)의 주장]\n{render(points[other])}\n\n"
                "이 중 가장 약한 근거 하나를 골라 반박하세요. 반박할 것이 없으면 빈 목록으로 두세요."
            )
            data = self._call(f"debate_{side}_r2", model, system, prompt, prompts.REBUTTAL_SCHEMA, security)
            rebuttals[side] = self._check((data.get("rebuttal") or [])[:MAX_REBUTTALS], deck, security, trade_date)
            all_statements += rebuttals[side]

        shared = sorted(valid_cards(points["bull"] + rebuttals["bull"]) & valid_cards(points["bear"] + rebuttals["bear"]))
        judge_prompt = (
            f"{user}\n[강세 담당 주장]\n{render(points['bull'])}\n[강세 담당의 반박]\n{render(rebuttals['bull'])}\n\n"
            f"[약세 담당 주장]\n{render(points['bear'])}\n[약세 담당의 반박]\n{render(rebuttals['bear'])}\n\n"
            f"[양쪽이 함께 인용한 카드(독립 근거로는 한 건)]\n{', '.join(shared) or '없음'}\n"
        )
        verdict_data = self._call(
            "judge", self.settings.judge_model, prompts.JUDGE_SYSTEM, judge_prompt, prompts.JUDGE_SCHEMA, security
        )
        agreed = self._check(verdict_data.get("agreed_facts"), deck, security, trade_date)
        reasoning = self._check(verdict_data.get("reasoning"), deck, security, trade_date)
        all_statements += agreed + reasoning
        analysis.debate = {
            "bull": [item for item in points["bull"] if item.ok],
            "bear": [item for item in points["bear"] if item.ok],
            "bull_rebuttal": [item for item in rebuttals["bull"] if item.ok],
            "bear_rebuttal": [item for item in rebuttals["bear"] if item.ok],
            "agreed": [item for item in agreed if item.ok],
            "reasoning": [item for item in reasoning if item.ok],
            "stronger_side": verdict_data.get("stronger_side", ""),
            "shared_cards": shared,
            "all_statements": all_statements,
        }
        return {
            "verdict": verdict_data.get("verdict", HOLD),
            "confidence": verdict_data.get("confidence", "낮음"),
            "key_cards": [str(card).strip().strip("{}") for card in verdict_data.get("key_cards") or []],
            "invalidation": verdict_data.get("invalidation") or [],
            "statements": agreed + reasoning + points["bull"] + points["bear"],
        }


def analysis_to_record(analysis: StockAnalysis) -> Dict[str, Any]:
    """Serializable view for the verdict log."""

    def dump(items):
        return [item.to_dict() for item in items]

    debate = {
        key: (dump(value) if isinstance(value, list) and value and isinstance(value[0], CheckedStatement) else value)
        for key, value in analysis.debate.items()
        if key != "all_statements"
    }
    return json.loads(
        json.dumps(
            {
                "verdict": analysis.verdict,
                "confidence": analysis.confidence,
                "method": analysis.method,
                "proposed_verdict": analysis.proposed_verdict,
                "proposed_confidence": analysis.proposed_confidence,
                "reviewer_lean": analysis.reviewer_lean,
                "previous_verdict": analysis.previous_verdict,
                "key_cards": analysis.key_cards,
                "adjustments": analysis.adjustments,
                "debate_reason": analysis.debate_reason,
                "changes": dump(analysis.changes),
                "hypotheses": dump(analysis.hypotheses),
                "counterpoints": dump(analysis.counterpoints),
                "invalidation": dump(analysis.invalidation),
                "dropped": dump(analysis.dropped),
                "debate": debate,
            },
            ensure_ascii=False,
        )
    )
