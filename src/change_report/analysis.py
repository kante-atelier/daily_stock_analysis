# -*- coding: utf-8 -*-
"""Per-stock analysis.

Day triage (quiet / active / data gap) -> Claude analyst on active days only ->
code-side source check -> verdict rules in code -> optional joker source
verification with rule re-application. Debate is kept behind a switch (off by
default). No AI ever raises a verdict or its confidence by agreeing.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Dict, FrozenSet, List, Optional, Set

from . import prompts
from .collector import EvidenceDeck
from .formatting import format_value
from .llm import LLMClient, LLMError, UsageLedger, describe_attempts
from .markets import STOCK_TOPICS, MarketSpec
from .models import STATUS_LABEL_KO, TOPIC_LABEL_KO, DataStatus, EvidenceCard, Security, Topic, market_key
from .settings import Settings
from .source_check import CheckedStatement, card_direction, check_all, valid_cards

logger = logging.getLogger(__name__)

HOLD, NEUTRAL, UP, DOWN = "보류", "중립", "상승", "하락"
QUIET, ACTIVE, GAP = "quiet", "active", "gap"
VALID_SESSIONS = 20  # a verdict speaks about the next 20 sessions and expires with them
HOLD_VALID_SESSIONS = 5  # "no verdict" is looked at again sooner
_DIRECTION_KO = {"up": "up(오름/많음)", "down": "down(내림/적음)", "flat": "flat(거의 그대로)", None: "없음"}
_VERDICT_BUCKET = {UP: "높음", DOWN: "낮음", NEUTRAL: "비슷함"}
_GAP_STATUS = (DataStatus.FETCH_FAILED, DataStatus.NO_PERMISSION, DataStatus.NOT_PUBLISHED)
_CRITICAL_TOPICS = (Topic.PRICE, Topic.DISCLOSURE, Topic.MARKET_ALERT)
MAX_DEBATE_POINTS = 3
MAX_REBUTTALS = 1


# The 20-session buckets each verdict stands for, as condition sentences quote them ('비슷함' 판단).
BUCKET_WORDS = {UP: ("높음", "매우 높음"), DOWN: ("낮음", "매우 낮음"), NEUTRAL: ("비슷함",)}
_QUOTED_BUCKET = re.compile(r"[\'\"‘“「『]\s*(매우 높음|매우 낮음|높음|낮음|비슷함)\s*[\'\"’”」』]")


def _names_other_bucket(text: str, verdict: str) -> bool:
    """True when a condition quotes a bucket that is not the one behind ``verdict``."""
    return any(word not in BUCKET_WORDS[verdict] for word in _QUOTED_BUCKET.findall(text or ""))


def state_from_outlook(bucket: str) -> str:
    """The displayed state is derived by code from the 20-session bucket."""
    if bucket in ("높음", "매우 높음"):
        return UP
    if bucket in ("낮음", "매우 낮음"):
        return DOWN
    return NEUTRAL if bucket == "비슷함" else HOLD


@dataclass
class Triage:
    level: str = QUIET  # quiet | active | gap
    triggers: List[str] = field(default_factory=list)  # why a new verdict is due
    missing: List[str] = field(default_factory=list)  # topics whose collection failed
    big: bool = False  # big-event day: use the higher model


def issue_is_valid(issue: Optional[Dict[str, Any]], trade_date: date) -> bool:
    return bool(issue) and str(issue.get("expires_on", "")) >= trade_date.isoformat()


def triage(
    settings: Settings,
    deck: EvidenceDeck,
    security: Security,
    trade_date: date,
    issue: Optional[Dict[str, Any]] = None,
    pending: str = "",
) -> Triage:
    """Collection health first, then change size. A failed lookup is never "quiet"."""
    result = Triage()
    for topic in _CRITICAL_TOPICS:
        status = deck.status(security.key, topic)
        if status is not None and status.status in _GAP_STATUS:
            result.missing.append(TOPIC_LABEL_KO[topic])
    price = deck.status(security.key, Topic.PRICE)
    if price is None or price.status != DataStatus.OK:
        result.level = GAP
        return result

    cards = deck.for_owner(security.key)
    new_events = [card for card in cards if card.kind == "event" and card.is_new]
    change = next((card.value for card in cards if card.metric == "change_pct"), None)
    ratio = next((card.value for card in cards if card.metric == "volume_ratio"), None)
    if new_events:
        result.triggers.append("새 공시·경보")
    if change is not None and abs(change) >= settings.active_move_pct:
        result.triggers.append("큰 가격 움직임")
    if ratio is not None and ratio >= settings.active_volume_ratio:
        result.triggers.append("거래량 급증")
    if pending:
        result.triggers.append(pending)
    if not issue:
        result.triggers.append("유효한 판정 없음")
    elif not issue_is_valid(issue, trade_date):
        result.triggers.append("이전 판정 만료")
    result.big = any(card.important for card in new_events) or (
        change is not None and abs(change) >= settings.big_move_pct
    )
    if result.triggers:
        result.level = ACTIVE
    elif result.missing:
        result.level = GAP
    return result


@dataclass
class StockAnalysis:
    security: Security
    verdict: str = HOLD
    confidence: str = "낮음"
    outlook_5d: str = ""  # bucket name, empty when there is no outlook
    outlook_20d: str = ""
    method: str = "none"  # ai | ai+debate | carried | facts_only | failed | none
    day_level: str = ACTIVE
    triggers: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    big_event: bool = False
    carried_over: bool = False
    issue: Dict[str, Any] = field(default_factory=dict)  # issue_id, issued_on, expires_on
    draft: Dict[str, Any] = field(default_factory=dict)  # what Claude proposed before any rule
    proposed_verdict: str = ""
    proposed_confidence: str = ""
    reviewer_lean: str = ""
    key_cards: List[str] = field(default_factory=list)
    adjustments: List[str] = field(default_factory=list)  # why the verdict was changed by code
    fallbacks: List[str] = field(default_factory=list)  # which substitute path answered
    models_used: Dict[str, str] = field(default_factory=dict)
    changes: List[CheckedStatement] = field(default_factory=list)
    hypotheses: List[CheckedStatement] = field(default_factory=list)
    risks: List[CheckedStatement] = field(default_factory=list)
    counterpoints: List[CheckedStatement] = field(default_factory=list)
    invalidation: List[CheckedStatement] = field(default_factory=list)
    debate: Dict[str, Any] = field(default_factory=dict)
    dropped: List[CheckedStatement] = field(default_factory=list)
    joker: Dict[str, Any] = field(default_factory=dict)
    opinion_split: bool = False
    previous_verdict: str = ""
    debate_reason: str = ""

    @property
    def flipped(self) -> bool:
        return (
            not self.carried_over
            and bool(self.previous_verdict)
            and HOLD not in (self.previous_verdict, self.verdict)
            and self.previous_verdict != self.verdict
        )

    @property
    def ai_not_run(self) -> bool:
        return self.method in ("failed", "facts_only")


@dataclass
class _Work:
    """Everything the rules need, kept unfiltered so they can be applied again."""

    verdict: str
    confidence: str
    outlook_5d: str
    outlook_20d: str
    key_cards: List[str]
    changes: List[CheckedStatement]
    hypotheses: List[CheckedStatement]
    risks: List[CheckedStatement]
    invalidation: List[CheckedStatement]
    against_up: List[CheckedStatement] = field(default_factory=list)
    against_down: List[CheckedStatement] = field(default_factory=list)
    extra_support: List[CheckedStatement] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def _lower(confidence: str) -> str:
    order = list(prompts.CONFIDENCES)
    return order[max(0, order.index(confidence) - 1)] if confidence in order else "낮음"


def card_table(cards: List[EvidenceCard]) -> str:
    lines = []
    for card in cards:
        flags = []
        if card.kind == "event":
            flags.append("새 공시" if card.is_new else "기존")
        elif card.topic == "sector":
            flags.append("업황 배경 지표(판정 근거 아님)" + (", 새 달 자료" if card.is_new else ""))
        elif not card.is_new:
            flags.append("참고용 과거 값")
        if card.revision_of:
            flags.append(f"정정(원 공시 {card.revision_of})")
        if card.stage:
            flags.append(f"단계: {card.stage}")
        if card.important:
            flags.append("중요")
        if card.metric.startswith("extract:"):
            flags.append("허비서 추출")
        if card.metric.startswith("fin:") and "배경" in card.note:
            flags.append("배경 자료(오늘의 변화 아님)")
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


def _card_ids(raw: Any) -> List[str]:
    return [str(card).strip().strip("{}") for card in raw or []]


class StockAnalyzer:
    def __init__(
        self,
        spec: MarketSpec,
        settings: Settings,
        llm: Optional[LLMClient],
        ledger: UsageLedger,
        joker: Any = None,  # joker.JokerDesk
    ):
        self.spec = spec
        self.settings = settings
        self.llm = llm
        self.ledger = ledger
        self.joker = joker
        self.debates_used = 0

    # -- helpers -------------------------------------------------------------
    def _call(self, role: str, model: str, system: str, user: str, schema: Dict[str, Any], analysis: StockAnalysis):
        assert self.llm is not None
        result = self.llm.complete_json(role=role, model=model, system=system, user=user, schema=schema)
        self.ledger.add(role, analysis.security.key, result)
        analysis.models_used[role] = result.model
        note = describe_attempts(result.attempts, result.model, result.backend)
        if note and note not in analysis.fallbacks:
            analysis.fallbacks.append(note)
        return result.data

    def _check(self, statements, deck, security, cutoff_day, require_card=True) -> List[CheckedStatement]:
        owners: Set[str] = {security.key, market_key(self.spec.code)}
        return check_all(statements, deck, owners, cutoff_day, require_card=require_card)

    def _new_issue(self, security: Security, trade_date: date, verdict: str) -> Dict[str, Any]:
        sessions = HOLD_VALID_SESSIONS if verdict == HOLD else VALID_SESSIONS
        return {
            "issue_id": f"{security.key}|{trade_date.isoformat()}",
            "issued_on": trade_date.isoformat(),
            "expires_on": self.spec.session_offset(trade_date, sessions).isoformat(),
        }

    # -- days without a new verdict -------------------------------------------
    def carry(
        self,
        security: Security,
        day: Triage,
        trade_date: date,
        issue: Optional[Dict[str, Any]] = None,
        previous_verdict: str = "",
    ) -> StockAnalysis:
        """Quiet day or data gap: no AI call. A still-valid verdict is carried, never re-issued."""
        analysis = StockAnalysis(
            security=security,
            previous_verdict=previous_verdict,
            day_level=day.level,
            triggers=list(day.triggers),
            missing=list(day.missing),
        )
        if issue_is_valid(issue, trade_date):
            assert issue is not None
            analysis.method = "carried"
            analysis.carried_over = True
            analysis.verdict = issue.get("verdict", HOLD)
            analysis.confidence = issue.get("confidence", "낮음")
            analysis.outlook_5d = issue.get("outlook_5d", "")
            analysis.outlook_20d = issue.get("outlook_20d", "")
            analysis.issue = {key: issue.get(key, "") for key in ("issue_id", "issued_on", "expires_on")}
        if day.level == GAP:
            analysis.adjustments.append(
                "자료 누락(" + ", ".join(day.missing or ["시세"]) + "): 오늘은 새 판정을 내지 않음. 조용한 날로 보지 않음"
            )
        return analysis

    # -- active day ------------------------------------------------------------
    def analyze(
        self,
        security: Security,
        deck: EvidenceDeck,
        trade_date: date,
        previous_verdict: str = "",
        day: Optional[Triage] = None,
    ) -> StockAnalysis:
        day = day or Triage(level=ACTIVE)
        analysis = StockAnalysis(
            security=security,
            previous_verdict=previous_verdict,
            day_level=day.level,
            triggers=list(day.triggers),
            missing=list(day.missing),
            big_event=day.big,
        )
        if self.llm is None:
            analysis.method = "facts_only"
            analysis.adjustments.append("AI 분석 미실행(로그인·설정 확인 필요): 확인된 사실만 제공")
            return analysis
        user = build_user_prompt(self.spec, deck, security, trade_date)
        model = self.settings.big_event_model if day.big else self.settings.analysis_model
        review: Dict[str, Any] = {}
        try:
            draft = self._call("analyst", model, prompts.ANALYST_SYSTEM, user, prompts.ANALYST_SCHEMA, analysis)
            if self.settings.debate_mode != "off":
                review = self._call(
                    "reviewer", self.settings.review_model, prompts.REVIEWER_SYSTEM, user, prompts.REVIEWER_SCHEMA,
                    analysis,
                )
        except LLMError as exc:
            logger.warning("Analysis failed for %s: %s", security.key, exc)
            analysis.method = "failed"
            analysis.adjustments.append(f"AI 분석 미실행({exc.reason_ko}): 확인된 사실만 제공")
            return analysis

        analysis.method = "ai"
        outlook_20d = draft.get("outlook_20d", prompts.NO_OUTLOOK)
        outlook_5d = draft.get("outlook_5d", prompts.NO_OUTLOOK)
        work = _Work(
            verdict=state_from_outlook(outlook_20d),
            confidence=draft.get("confidence", "낮음"),
            outlook_5d=outlook_5d if outlook_5d in prompts.BUCKETS else "",
            outlook_20d=outlook_20d if outlook_20d in prompts.BUCKETS else "",
            key_cards=_card_ids(draft.get("key_cards")),
            changes=self._check(draft.get("changes"), deck, security, trade_date),
            hypotheses=self._check(draft.get("hypotheses"), deck, security, trade_date),
            risks=self._check(draft.get("risks"), deck, security, trade_date),
            invalidation=self._check(draft.get("invalidation"), deck, security, trade_date),
            against_up=self._check(review.get("against_bull"), deck, security, trade_date),
            against_down=self._check(review.get("against_bear"), deck, security, trade_date),
        )
        analysis.proposed_verdict, analysis.proposed_confidence = work.verdict, work.confidence
        analysis.reviewer_lean = review.get("lean", "")
        analysis.draft = {
            "model": analysis.models_used.get("analyst", model),
            "verdict": work.verdict,
            "confidence": work.confidence,
            "outlook_5d": outlook_5d,
            "outlook_20d": outlook_20d,
            "key_cards": list(work.key_cards),
        }

        reason = self._debate_reason(security, deck, work.verdict, analysis.reviewer_lean, previous_verdict)
        if reason:
            try:
                judged = self._debate(security, deck, trade_date, user, analysis)
            except LLMError as exc:
                logger.warning("Debate failed for %s: %s", security.key, exc)
                work.notes.append(f"토론 미실행({exc.reason_ko}): 분석·검토 결과만 사용")
            else:
                analysis.method = "ai+debate"
                analysis.debate_reason = reason
                work.verdict, work.confidence = judged["verdict"], judged["confidence"]
                work.outlook_20d, work.outlook_5d = _VERDICT_BUCKET.get(work.verdict, ""), ""
                work.key_cards = judged["key_cards"]
                work.invalidation = self._check(judged["invalidation"], deck, security, trade_date)
                work.extra_support = judged["statements"]

        self._finalize(analysis, deck, work)
        if self.joker is not None:
            self._joker_review(analysis, deck, work, trade_date)
        analysis.issue = self._new_issue(security, trade_date, analysis.verdict)
        return analysis

    def _joker_review(self, analysis: StockAnalysis, deck: EvidenceDeck, work: _Work, trade_date: date) -> None:
        opinion = self.joker.review(analysis, deck, trade_date)
        analysis.joker = opinion
        if opinion.get("status") != "done":
            return
        card_id = opinion.get("card_id", "")
        if opinion.get("result") == "반박" and opinion.get("quote_verified"):
            # A refutation backed by the original text removes the card; the same rules run again.
            work.notes.append(f"조커 반박이 원문으로 확인됨: {card_id} 카드를 빼고 같은 규칙으로 다시 계산")
            self._finalize(analysis, deck, work, excluded=frozenset({card_id}))
            opinion["excluded_card"] = card_id
        elif opinion.get("result") == "반박":
            analysis.opinion_split = True
            analysis.adjustments.append("의견 갈림(조커의 반박은 원문 대조를 통과하지 못함): 판정은 그대로 유지")
        # "지지" is recorded only: agreement never raises the verdict or its confidence.

    # -- final verdict rules (code, not AI) ----------------------------------
    def _finalize(
        self, analysis: StockAnalysis, deck: EvidenceDeck, work: _Work, excluded: FrozenSet[str] = frozenset()
    ) -> None:
        def live(items: List[CheckedStatement]) -> List[CheckedStatement]:
            return [
                replace(item, ok=False, problems=item.problems + ["조커 반박으로 제외된 카드 사용"])
                if item.ok and excluded.intersection(item.cards) else item
                for item in items
            ]

        security = analysis.security
        changes, hypotheses, risks = live(work.changes), live(work.hypotheses), live(work.risks)
        invalidation = live(work.invalidation)
        against_up, against_down = live(work.against_up), live(work.against_down)
        notes = list(work.notes)
        verdict, confidence = work.verdict, work.confidence
        outlook_5d, outlook_20d = work.outlook_5d, work.outlook_20d
        usable = valid_cards(changes + hypotheses + risks + live(work.extra_support)) - excluded
        valid_keys = [card for card in work.key_cards if card in usable]
        lost_keys = [card for card in work.key_cards if card not in usable]

        if verdict in (UP, DOWN):
            if not valid_keys:
                notes.append(f"핵심 근거가 출처 검사를 통과하지 못해 판정을 {verdict}에서 보류로 변경")
                verdict, confidence = HOLD, "낮음"
            elif lost_keys:
                notes.append(f"핵심 근거 일부 탈락({', '.join(lost_keys)}): 확신도를 한 단계 낮춤")
                confidence = _lower(confidence)

        if analysis.method == "ai" and verdict in (UP, DOWN) and analysis.reviewer_lean:
            opposite = {UP: DOWN, DOWN: UP}[verdict]
            if analysis.reviewer_lean == opposite:
                notes.append(f"분석({verdict})과 독립 검토({analysis.reviewer_lean})가 정반대: 중립으로 낮춤")
                verdict, confidence = NEUTRAL, "낮음"
            elif analysis.reviewer_lean != verdict:
                notes.append(f"독립 검토는 {analysis.reviewer_lean}: 확신도를 한 단계 낮춤")
                confidence = _lower(confidence)

        price = deck.status(security.key, Topic.PRICE)
        alert = deck.status(security.key, Topic.MARKET_ALERT)
        if price is None or price.status != DataStatus.OK:
            notes.append("오늘 시세를 확인하지 못해 판정 보류")
            verdict, confidence = HOLD, "낮음"
        if alert is not None and alert.status == DataStatus.OK:
            notes.append("거래정지·시장경보 지정 종목: 판정 보류")
            verdict, confidence = HOLD, "낮음"
        elif alert is not None and alert.status == DataStatus.FETCH_FAILED and verdict != HOLD:
            notes.append("거래정지·시장경보 여부를 확인하지 못함: 확신도 낮음으로 제한")
            confidence = "낮음"

        if verdict == HOLD and any(item.ok for item in invalidation):
            # 2026-12-11 S-Oil: verdict 보류 while the AI wrote "'비슷함' 판단을 버립니다". A hold has no view to
            # give up, so its conditions are left out (not counted as source-check failures).
            notes.append("보류 판정이라 '판단을 버릴 조건'은 싣지 않음")
            invalidation = []
        elif verdict in BUCKET_WORDS:
            mismatched = [item for item in invalidation if item.ok and _names_other_bucket(item.text, verdict)]
            if mismatched:
                notes.append(f"판정({verdict})과 다른 전망을 가리키는 조건 {len(mismatched)}개는 싣지 않음")
                invalidation = [item for item in invalidation if item not in mismatched]
        if verdict == HOLD:
            outlook_5d = outlook_20d = ""
        elif verdict == NEUTRAL:
            outlook_20d = "비슷함"
            outlook_5d = "비슷함" if outlook_5d else ""

        if verdict == UP:
            counter = against_up
        elif verdict == DOWN:
            counter = against_down
        else:
            counter = against_up[:1] + against_down[:1]
        everything = (
            changes + hypotheses + risks + against_up + against_down + invalidation
            + analysis.debate.get("all_statements", [])
        )
        analysis.counterpoints = [item for item in counter if item.ok]
        analysis.dropped = [item for item in everything if not item.ok]
        analysis.changes = [item for item in changes if item.ok]
        analysis.hypotheses = [item for item in hypotheses if item.ok]
        analysis.risks = [item for item in risks if item.ok]
        analysis.invalidation = [item for item in invalidation if item.ok]
        analysis.adjustments = notes
        analysis.verdict, analysis.confidence, analysis.key_cards = verdict, confidence, valid_keys
        analysis.outlook_5d, analysis.outlook_20d = outlook_5d, outlook_20d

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
        if {verdict, reviewer_lean} == {UP, DOWN}:
            return "분석과 독립 검토가 정반대"
        if previous_verdict in (UP, DOWN) and verdict in (UP, DOWN) and previous_verdict != verdict:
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
            data = self._call(f"debate_{side}_r1", model, system, user, prompts.DEBATER_SCHEMA, analysis)
            points[side] = self._check((data.get("points") or [])[:MAX_DEBATE_POINTS], deck, security, trade_date)
            all_statements += points[side]

        rebuttals: Dict[str, List[CheckedStatement]] = {}
        for (side, system), other in zip(sides, ("bear", "bull")):
            prompt = (
                f"{user}\n[상대({'하락' if other == 'bear' else '상승'} 담당)의 주장]\n{render(points[other])}\n\n"
                "이 중 가장 약한 근거 하나를 골라 반박하세요. 반박할 것이 없으면 빈 목록으로 두세요."
            )
            data = self._call(f"debate_{side}_r2", model, system, prompt, prompts.REBUTTAL_SCHEMA, analysis)
            rebuttals[side] = self._check((data.get("rebuttal") or [])[:MAX_REBUTTALS], deck, security, trade_date)
            all_statements += rebuttals[side]

        shared = sorted(valid_cards(points["bull"] + rebuttals["bull"]) & valid_cards(points["bear"] + rebuttals["bear"]))
        judge_prompt = (
            f"{user}\n[상승 담당 주장]\n{render(points['bull'])}\n[상승 담당의 반박]\n{render(rebuttals['bull'])}\n\n"
            f"[하락 담당 주장]\n{render(points['bear'])}\n[하락 담당의 반박]\n{render(rebuttals['bear'])}\n\n"
            f"[양쪽이 함께 인용한 카드(독립 근거로는 한 건)]\n{', '.join(shared) or '없음'}\n"
        )
        verdict_data = self._call(
            "judge", self.settings.judge_model, prompts.JUDGE_SYSTEM, judge_prompt, prompts.JUDGE_SCHEMA, analysis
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
                "outlook_5d": analysis.outlook_5d,
                "outlook_20d": analysis.outlook_20d,
                "probability_5d": prompts.BUCKET_PROBABILITY.get(analysis.outlook_5d),
                "probability_20d": prompts.BUCKET_PROBABILITY.get(analysis.outlook_20d),
                "method": analysis.method,
                "day_level": analysis.day_level,
                "triggers": analysis.triggers,
                "missing": analysis.missing,
                "big_event": analysis.big_event,
                "carried_over": analysis.carried_over,
                "opinion_split": analysis.opinion_split,
                "reviewer_lean": analysis.reviewer_lean,
                "previous_verdict": analysis.previous_verdict,
                "key_cards": analysis.key_cards,
                "adjustments": analysis.adjustments,
                "fallbacks": analysis.fallbacks,
                "models_used": analysis.models_used,
                "debate_reason": analysis.debate_reason,
                "changes": dump(analysis.changes),
                "hypotheses": dump(analysis.hypotheses),
                "risks": dump(analysis.risks),
                "counterpoints": dump(analysis.counterpoints),
                "invalidation": dump(analysis.invalidation),
                "dropped": dump(analysis.dropped),
                "debate": debate,
            },
            ensure_ascii=False,
        )
    )
