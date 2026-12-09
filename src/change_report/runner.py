# -*- coding: utf-8 -*-
"""One daily run: collect -> analyze -> log verdicts -> attach references ->
send -> log delivery -> save state."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Dict, List, Optional

from .analysis import StockAnalysis, StockAnalyzer, analysis_to_record
from .broadcast import broadcast_reference
from .collector import EvidenceDeck, collect
from .llm import LLMClient, UsageLedger, build_llm
from .markets import MarketSpec, build_market
from .models import market_key
from .providers.base import RunContext
from .report import render_header, render_stock
from .settings import Settings
from .store import Store
from .telegram import TelegramSender

logger = logging.getLogger(__name__)

REPORT_VERSION = 1
SCHEMA_VERSION = 1
# Daily prices need a few minutes after the 15:30 close to settle.
SESSION_SETTLE = time(15, 45)


@dataclass
class RunOutcome:
    status: str  # sent | preview | skipped | send_failed
    reason: str = ""
    trade_date: str = ""
    messages: List[str] = field(default_factory=list)
    analyses: List[StockAnalysis] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status != "send_failed"


def _metric(deck: EvidenceDeck, owner: str, metric: str) -> Optional[float]:
    for card in deck.for_owner(owner):
        if card.metric == metric:
            return card.value
    return None


def run(
    market: str = "KR",
    *,
    now: Optional[datetime] = None,
    force: bool = False,
    dry_run: bool = False,
    use_ai: bool = True,
    settings: Optional[Settings] = None,
    spec: Optional[MarketSpec] = None,
    llm: Optional[LLMClient] = None,
    sender: Optional[TelegramSender] = None,
) -> RunOutcome:
    settings = settings or Settings.from_env()
    spec = spec or build_market(market, settings)
    now = (now or datetime.now(spec.tz)).astimezone(spec.tz)
    today = now.date()

    store = Store(settings.data_dir)
    state: Dict[str, Any] = store.load_state()
    on_time = spec.is_session(today) and now.time() >= SESSION_SETTLE
    if on_time:
        trade_date = today
    else:
        # Outside report hours the only thing left to report is the last finished session.
        trade_date = spec.previous_session(today) if spec.is_session(today) else spec.last_session_on_or_before(today)
    report_key = f"{spec.code}|{trade_date.isoformat()}|v{REPORT_VERSION}"
    # Catch-up: a computer that was asleep at report time sends the missed report
    # at its next run. Only for an installation that has already sent one before.
    catch_up = bool(state.get("sent")) and report_key not in state["sent"]
    if not on_time and not force and not catch_up:
        reason = "장 마감 전" if spec.is_session(today) else "휴장일"
        logger.info("No report to send now (%s)", "session open" if spec.is_session(today) else "market closed")
        return RunOutcome(status="skipped", reason=reason, trade_date=today.isoformat())
    if not force and not dry_run and report_key in state.get("sent", {}):
        logger.info("Report %s was already sent; skipping", report_key)
        return RunOutcome(status="skipped", reason="이미 발송함", trade_date=trade_date.isoformat())

    state["watch_codes"] = [security.code for security in spec.securities]
    ctx = RunContext(
        market=spec.code,
        trade_date=trade_date,
        prev_trade_date=spec.previous_session(trade_date),
        cutoff=now,
        collected_at=now.isoformat(timespec="seconds"),
        state=state,
    )
    deck = collect(spec, ctx)

    if llm is None and use_ai:
        llm = build_llm(settings.llm_backend, claude_bin=settings.claude_bin, api_key=settings.anthropic_api_key)
        if llm is None:
            logger.warning("LLM backend %s is not available; sending facts only", settings.llm_backend)
    ledger = UsageLedger()
    analyzer = StockAnalyzer(spec, settings, llm if use_ai else None, ledger)
    last_verdicts: Dict[str, Dict[str, str]] = state.setdefault("last_verdicts", {})
    analyses: List[StockAnalysis] = []
    for security in spec.securities:
        last = last_verdicts.get(security.key, {})
        if last.get("date") == trade_date.isoformat():
            previous = last.get("previous", "")  # same-day re-run
        else:
            previous = last.get("verdict", "")
        analyses.append(analyzer.analyze(security, deck, trade_date, previous))

    # Verdicts are logged before anything else can touch them.
    run_id = now.strftime("%Y%m%dT%H%M%S%z")
    market_cards = [card.to_dict() for card in deck.for_owner(market_key(spec.code))]
    if not dry_run:
        for analysis in analyses:
            key = analysis.security.key
            statuses = {
                topic: {"status": result.status.value, "provider": result.provider, "detail": result.detail}
                for topic, result in deck.results.get(key, {}).items()
            }
            store.append(
                trade_date.isoformat(),
                {
                    "type": "verdict",
                    "schema": SCHEMA_VERSION,
                    "run_id": run_id,
                    "report_key": report_key,
                    "market": spec.code,
                    "trade_date": trade_date.isoformat(),
                    "session_basis": spec.session_label,
                    "cutoff": ctx.collected_at,
                    "security": key,
                    "name": analysis.security.name,
                    "close": _metric(deck, key, "close"),
                    "index_close": _metric(deck, market_key(spec.code), "close"),
                    "return_20d": _metric(deck, key, "return_20d"),
                    "analysis": analysis_to_record(analysis),
                    "cards": [card.to_dict() for card in deck.for_owner(key)],
                    "market_cards": market_cards,
                    "data_status": statuses,
                    "llm_backend": settings.llm_backend,
                    "models": {
                        "analysis": settings.analysis_model,
                        "review": settings.review_model,
                        "debate": settings.debate_model,
                        "judge": settings.judge_model,
                    },
                    "usage": ledger.for_security(key),
                },
            )

    # Broadcast opinions are attached only now, after the verdicts are fixed.
    messages = [render_header(spec, deck, trade_date, now, analyses)]
    for analysis in analyses:
        messages += render_stock(spec, deck, analysis, broadcast_reference(analysis.security))

    outcome = RunOutcome(
        status="preview",
        trade_date=trade_date.isoformat(),
        messages=messages,
        analyses=analyses,
        usage=ledger.totals(),
    )
    if dry_run:
        return outcome

    sender = sender or TelegramSender(settings.telegram_bot_token, settings.telegram_chat_id)
    sent = sender.send(messages)
    sent_at = datetime.now(spec.tz).isoformat(timespec="seconds")
    store.append(
        trade_date.isoformat(),
        {
            "type": "delivery",
            "schema": SCHEMA_VERSION,
            "run_id": run_id,
            "report_key": report_key,
            "channel": "telegram",
            "ok": sent,
            "scheduled": f"{trade_date.isoformat()} {spec.report_time}",
            "sent_at": sent_at if sent else None,
            "usage_total": ledger.totals(),
        },
    )
    for analysis in analyses:
        last_verdicts[analysis.security.key] = {
            "date": trade_date.isoformat(),
            "verdict": analysis.verdict,
            "previous": analysis.previous_verdict,
        }
    if sent:
        state.setdefault("sent", {})[report_key] = sent_at
        # Keep the sent ledger small.
        state["sent"] = dict(sorted(state["sent"].items())[-60:])
    store.save_state(state)
    outcome.status = "sent" if sent else "send_failed"
    if not sent:
        outcome.reason = "텔레그램 발송 실패"
    logger.info("Change report %s finished: %s, tokens %s", report_key, outcome.status, ledger.totals())
    return outcome
