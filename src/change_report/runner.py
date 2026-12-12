# -*- coding: utf-8 -*-
"""One daily run: resend anything undelivered -> collect -> triage -> analyze
only what changed -> log verdicts -> attach references -> send (or keep for a
later resend) -> save state."""

from __future__ import annotations

import logging
import time as time_module
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Dict, List, Optional

from .analysis import ACTIVE, GAP, HOLD, StockAnalysis, StockAnalyzer, analysis_to_record, build_user_prompt, triage
from .broadcast import build_desk as build_broadcast_desk, holding_text, render_messages as broadcast_messages
from . import forecast_ledger, shadow_rules
from . import weekly as weekly_edition
from .collector import EvidenceDeck, collect, fetch_original
from .event_cards import add_correction_cards, add_financial_background
from .hermes import MAX_DOCS_PER_STOCK, HermesDesk, momentum_baseline
from .joker import AUDIT, COMMON_RISK, JokerBudget, JokerDesk, week_key
from .llm import (
    ApiBudget, LLMClient, UsageLedger, build_claude, build_hermes, build_joker, hermes_block_reason, parse_prices,
)
from .markets import MarketSpec, build_market
from .models import Topic, market_key
from .prompts import BUCKET_PROBABILITY, PROMPT_VERSION
from .providers.base import RunContext
from .scoring import HORIZONS, SCORING_EVENT, SCORING_VERSION
from .report import _esc, render_header, render_stock
from .settings import Settings
from .store import Store
from .telegram import TelegramSender
from .stocknote import digest as note_digest
from .stocknote import publish as note_publish
from .stocknote.lock import lock_hash
from .stocknote.note import build_note, lock_rows_from, report_id as note_report_id
from .stocknote.news import NewsDesk
from .tracking import load_profiles
from .stocknote.notion import NotionArchive
from .stocknote.sources import load_registry
from .stocknote.render import render_html

logger = logging.getLogger(__name__)

REPORT_VERSION = 1
SCHEMA_VERSION = 2
# Daily prices need a few minutes after the 15:30 close to settle.
SESSION_SETTLE = time(15, 45)
MAX_SEND_WAIT_SECONDS = 3 * 3600
_sleep = time_module.sleep  # replaced in tests
LATE_NOTICE = "⏰ <b>지연 발송</b>: 앞서 보내지 못해 보관해 둔 보고서입니다."
# Fixed weights: only Claude's rule-checked verdict counts. Never tuned automatically.
VERDICT_WEIGHTS = {
    "claude": 1, "joker": 0, "glm_shadow": 0, "momentum_rule": 0, "broadcast": 0,
    **{name: 0 for name in shadow_rules.RULE_NAMES},
}


@dataclass
class RunOutcome:
    status: str  # sent | preview | skipped | send_failed
    reason: str = ""
    trade_date: str = ""
    messages: List[str] = field(default_factory=list)
    analyses: List[StockAnalysis] = field(default_factory=list)
    usage: Dict[str, int] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    note: Dict[str, Any] = field(default_factory=dict)
    note_html: str = ""
    delivery_format: str = ""  # pdf | text

    @property
    def ok(self) -> bool:
        return self.status != "send_failed"


def _metric(deck: EvidenceDeck, owner: str, metric: str) -> Optional[float]:
    for card in deck.for_owner(owner):
        if card.metric == metric:
            return card.value
    return None


def _resend_outbox(store: Store, sender: TelegramSender, state: Dict[str, Any], spec: MarketSpec) -> List[str]:
    """Deliver reports kept from an earlier failed send. Returns notes for today's header."""
    notes: List[str] = []
    for path, item in store.load_outbox():
        report_key = str(item.get("report_key", ""))
        unsent = sender.send_pending(list(item.get("messages") or []))
        if unsent:
            store.save_outbox(report_key, unsent, {key: item[key] for key in ("trade_date", "run_id") if key in item})
            logger.error("Kept report is still undelivered: %s", report_key)
            continue
        sent_at = datetime.now(spec.tz).isoformat(timespec="seconds")
        store.append(
            str(item.get("trade_date") or sent_at[:10]),
            {
                "type": "delivery",
                "schema": SCHEMA_VERSION,
                "run_id": item.get("run_id", ""),
                "report_key": report_key,
                "channel": "telegram",
                "ok": True,
                "resent": True,
                "sent_at": sent_at,
            },
        )
        state.setdefault("sent", {})[report_key] = sent_at
        path.unlink()
        store.save_state(state)
        notes.append(f"보관해 둔 보고서({item.get('trade_date', '')})를 지연 발송함")
        logger.info("Kept report delivered late: %s", report_key)
    return notes


def _extract_filing_cards(spec: MarketSpec, deck: EvidenceDeck, hermes: HermesDesk) -> None:
    """Let the helper find figures in new important filings; only verified ones become cards."""
    for security in spec.securities:
        parents = [
            card for card in deck.for_owner(security.key)
            if card.kind == "event" and card.is_new and card.important and card.doc_id
        ][:MAX_DOCS_PER_STOCK]
        for parent in parents:
            if hermes.down:
                return
            original = fetch_original(spec, deck, parent)
            if original:
                deck.add_cards(hermes.extract_cards(security, parent, original))


def _parse_hhmm(text: str) -> Optional[time]:
    try:
        hour, minute = (int(part) for part in text.split(":", 1))
        return time(hour, minute)
    except (ValueError, AttributeError):
        return None


def _wait_for_send_time(spec: MarketSpec, send_time: str, trade_date, current: Optional[datetime] = None) -> float:
    """Hold a finished report until the fixed send time (same day only, bounded wait). Returns seconds waited."""
    target = _parse_hhmm(send_time)
    if target is None:
        return 0.0
    current = (current or datetime.now(spec.tz)).astimezone(spec.tz)
    if current.date() != trade_date:
        return 0.0
    seconds = (datetime.combine(trade_date, target, tzinfo=spec.tz) - current).total_seconds()
    if 0 < seconds <= MAX_SEND_WAIT_SECONDS:
        logger.info("Report ready; waiting %.0f s for the send time %s", seconds, send_time)
        _sleep(seconds)
        return seconds
    return 0.0


def _hold_until_send_time(spec: MarketSpec, send_time: str, day, current: Optional[datetime] = None) -> bool:
    """Closed-day sends: wait for the send time when it is near, refuse when it is still far off."""
    target = _parse_hhmm(send_time)
    current = (current or datetime.now(spec.tz)).astimezone(spec.tz)
    if target is None or current.time() >= target:
        return True
    if (datetime.combine(day, target, tzinfo=spec.tz) - current).total_seconds() > MAX_SEND_WAIT_SECONDS:
        return False
    _wait_for_send_time(spec, send_time, day, current)
    return True


def run(
    market: str = "KR",
    *,
    now: Optional[datetime] = None,
    force: bool = False,
    dry_run: bool = False,
    use_ai: bool = True,
    weekly: bool = False,
    settings: Optional[Settings] = None,
    spec: Optional[MarketSpec] = None,
    llm: Optional[LLMClient] = None,
    joker_llm: Optional[LLMClient] = None,
    hermes_llm: Optional[LLMClient] = None,
    sender: Optional[TelegramSender] = None,
) -> RunOutcome:
    settings = settings or Settings.from_env()
    spec = spec or build_market(market, settings)
    now = (now or datetime.now(spec.tz)).astimezone(spec.tz)
    today = now.date()

    store = Store(settings.data_dir)
    state: Dict[str, Any] = store.load_state()
    sender = sender or TelegramSender(settings.telegram_bot_token, settings.telegram_chat_id)
    ops_notes: List[str] = [] if dry_run else _resend_outbox(store, sender, state, spec)
    archive = NotionArchive(settings.notion_token, settings.notion_parent_page_id)
    if not dry_run and settings.stocknote_enabled:
        ops_notes += note_publish.retry_notion(state, archive, settings.data_dir)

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
    if weekly or (not on_time and not force and not catch_up and not spec.is_session(today)):
        # A closed day: the weekly edition on the last day of a weekend or long holiday, a one-line notice on a single one.
        closed = weekly_edition.run_closed_day(
            spec, settings, store, state, sender, archive, now, dry_run=dry_run, force=weekly,
            wait=lambda day: _hold_until_send_time(spec, settings.send_time, day, now),
        )
        if closed is not None:
            return RunOutcome(
                status=closed["status"], reason=closed["reason"], trade_date=today.isoformat(), notes=ops_notes,
                messages=closed.get("messages", []), note=closed.get("note", {}), note_html=closed.get("note_html", ""),
                delivery_format=closed.get("format", ""),
            )
    if not on_time and not force and not catch_up:
        reason = "장 마감 전" if spec.is_session(today) else "휴장일"
        logger.info("No report to send now (%s)", "session open" if spec.is_session(today) else "market closed")
        return RunOutcome(status="skipped", reason=reason, trade_date=today.isoformat(), notes=ops_notes)
    if not force and not dry_run and report_key in state.get("sent", {}):
        logger.info("Report %s was already sent; skipping", report_key)
        return RunOutcome(status="skipped", reason="이미 발송함", trade_date=trade_date.isoformat(), notes=ops_notes)
    if not force and not dry_run and any(item.get("report_key") == report_key for _, item in store.load_outbox()):
        # Already analyzed and logged; only the delivery is missing. Do not analyze twice.
        logger.error("Report %s is kept for resend; Telegram is still failing", report_key)
        return RunOutcome(
            status="send_failed", reason="텔레그램 발송 실패(보관 중, 다음 실행 때 다시 보냄)",
            trade_date=trade_date.isoformat(),
        )

    state["watch_codes"] = [security.code for security in spec.securities]
    if spec.combined_close_time and now.date() == trade_date and now.strftime("%H:%M") < spec.combined_close_time:
        # Stock closes are the combined KRX+NXT last trade; before NXT closes they are still moving.
        ops_notes.append(f"넥스트레이드 마감({spec.combined_close_time}) 전에 실행: 종목 종가·거래량이 확정 전 값")
    ctx = RunContext(
        market=spec.code,
        trade_date=trade_date,
        prev_trade_date=spec.previous_session(trade_date),
        cutoff=now,
        collected_at=now.isoformat(timespec="seconds"),
        state=state,
    )
    deck = collect(spec, ctx)
    add_correction_cards(spec, deck)
    add_financial_background(spec, deck, state)

    ledger = UsageLedger()
    budget = ApiBudget(
        settings.data_dir / "api_spend.json", settings.api_monthly_cap_usd, parse_prices(settings.api_prices),
        today=lambda: today,
    )
    if use_ai:
        if llm is None:
            llm = build_claude(settings, budget)
            if llm is None:
                logger.warning("No Claude backend is available; sending facts only")
        if joker_llm is None:
            joker_llm = build_joker(settings)
        if hermes_llm is None:
            hermes_llm = build_hermes(settings)
    else:
        llm = joker_llm = hermes_llm = None

    hermes = HermesDesk(
        hermes_llm, settings.hermes_model, ledger, off_reason="" if hermes_llm else hermes_block_reason(settings)
    )
    _extract_filing_cards(spec, deck, hermes)
    joker: Optional[JokerDesk] = None
    if use_ai and settings.joker_backend != "off":
        joker = JokerDesk(
            spec,
            joker_llm,
            settings.joker_model,
            JokerBudget(settings.data_dir / "joker_budget.json", settings.joker_max_per_day, settings.joker_max_per_week),
            ledger,
            unavailable_reason="조커 실행 파일 없음" if settings.joker_backend == "codex_cli" else "",
        )
    analyzer = StockAnalyzer(spec, settings, llm, ledger, joker)

    issues: Dict[str, Dict[str, Any]] = state.setdefault("issues", {})
    pending: Dict[str, str] = state.setdefault("needs_analysis", {})
    last_verdicts: Dict[str, Dict[str, str]] = state.setdefault("last_verdicts", {})
    analyses: List[StockAnalysis] = []
    for security in spec.securities:
        key = security.key
        last = last_verdicts.get(key, {})
        if last.get("date") == trade_date.isoformat():
            previous = last.get("previous", "")  # same-day re-run
        else:
            previous = last.get("verdict", "")
        issue = issues.get(key)
        day = triage(settings, deck, security, trade_date, issue, pending.get(key, ""))
        if day.level == ACTIVE:
            analyses.append(analyzer.analyze(security, deck, trade_date, previous, day))
        else:
            analyses.append(analyzer.carry(security, day, trade_date, issue, previous))

    # Comparison baselines, recorded every day and never fed back into a verdict.
    index_return = _metric(deck, market_key(spec.code), "return_20d")
    baselines: Dict[str, Dict[str, Any]] = {}
    for security in spec.securities:
        baselines[security.key] = {
            "momentum_20d": momentum_baseline(_metric(deck, security.key, "return_20d"), index_return),
            "glm_shadow": hermes.shadow_verdict(security, build_user_prompt(spec, deck, security, trade_date)),
        }
    # Shadow rules: computed by code from raw rows and written to the log only.
    # They are evaluated after every prompt has been built and are never rendered.
    shadow_policy = shadow_rules.load_policy()
    frames: Dict[str, Any] = state.get("_frames", {})
    shadows = {
        security.key: shadow_rules.evaluate(frames.get(security.key), trade_date, shadow_policy)
        for security in spec.securities
    }
    if use_ai and settings.hermes_enabled and hermes.down:
        ops_notes.append(f"허비서 연결 실패({hermes.down}): 그림자 판정·본문 값 추출을 건너뜀. 판정에는 영향 없음")

    # Weekly joker jobs: a blind audit on a hash-drawn day, and a common-risk check at week end.
    audit: Dict[str, Any] = {}
    common: Dict[str, Any] = {}
    if joker is not None and joker.llm is not None:
        target = joker.audit_target(trade_date, spec.securities)
        if target is not None and joker.budget.used(trade_date, AUDIT)[1] == 0:
            # Fresh call, cards only: no Claude answer, no operating verdict, no broadcast opinion.
            audit = joker.blind_audit(target, build_user_prompt(spec, deck, target, trade_date), trade_date)
            audit["security"] = target.key
        week_ends = week_key(spec.next_session(trade_date)) != week_key(trade_date)
        if week_ends and joker.budget.used(trade_date, COMMON_RISK)[1] == 0:
            common = joker.common_risk(analyses, deck, trade_date)

    api_calls = getattr(llm, "api_calls", 0)
    llm_events = list(getattr(llm, "events", []))
    if api_calls:
        ops_notes.append(
            f"Claude 구독 대신 API 크레딧으로 {api_calls}회 호출함 · 이번 달 추정 사용액 "
            f"${budget.spent():.2f} / 멀린 상한 ${budget.cap_usd:.2f}"
        )
    if any(event["backend"] == "anthropic_api_cap" for event in llm_events):
        ops_notes.append(f"API 크레딧은 멀린 월 상한(${budget.cap_usd:.2f})에 도달해 쓰지 않음")

    # Verdicts are logged before anything else can touch them.
    run_id = now.strftime("%Y%m%dT%H%M%S%z")
    market_cards = [card.to_dict() for card in deck.for_owner(market_key(spec.code))]
    scoring_start = spec.next_session(trade_date).isoformat()
    book: Optional[forecast_ledger.Book] = None
    if not dry_run:
        try:
            book = forecast_ledger.Book(store)
        except Exception as exc:  # the verdicts must still be logged
            logger.error("Forecast ledger could not be read: %s", type(exc).__name__)
            ops_notes.append("예측 원장을 읽지 못함: 오늘 채점 기록·가격 보존을 건너뜀")
        for analysis in analyses:
            key = analysis.security.key
            if book is not None:
                forecast_id, rerun_of = book.new_verdict_id(key, trade_date.isoformat(), run_id)
            else:
                forecast_id, rerun_of = forecast_ledger.verdict_base_id(key, trade_date.isoformat()), ""
            statuses = {
                topic: {
                    "status": result.status.value, "provider": result.provider, "detail": result.detail,
                    "fallback_from": result.fallback_from,
                }
                for topic, result in deck.results.get(key, {}).items()
            }
            scored = analysis.verdict != HOLD
            sent_verdict = {
                "verdict": analysis.verdict,
                "confidence": analysis.confidence,
                "outlook_5d": analysis.outlook_5d,
                "outlook_20d": analysis.outlook_20d,
                "probability_5d": BUCKET_PROBABILITY.get(analysis.outlook_5d),
                "probability_20d": BUCKET_PROBABILITY.get(analysis.outlook_20d),
            }
            logged = store.append(
                trade_date.isoformat(),
                {
                    "type": "verdict",
                    "schema": SCHEMA_VERSION,
                    "forecast_id": forecast_id,
                    "rerun_of": rerun_of,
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
                    "issue": {
                        **analysis.issue,
                        "issued_at": ctx.collected_at if not analysis.carried_over else "",
                        "carried_over": analysis.carried_over,
                    },
                    "prompt_version": PROMPT_VERSION,
                    "scoring": {
                        "scoring_version": SCORING_VERSION,
                        "event": SCORING_EVENT,
                        "start": "open of the first session after delivery, stock and index alike",
                        "end": "close of the Nth session counted from that session",
                        "start_session": scoring_start,
                        "horizons_sessions": list(HORIZONS),
                        "scored": scored,  # a hold is never scored; neutral is
                        "new_sample": scored and not analysis.carried_over,  # carried verdicts are not new samples
                    },
                    # The bundle: what Claude proposed, what the joker said, what was sent.
                    "claude_draft": analysis.draft,
                    "joker_opinion": analysis.joker,
                    "sent_verdict": sent_verdict,
                    "baselines": baselines[key],
                    "shadow_rules": shadows[key],
                    "policies": shadow_rules.virtual_policies(sent_verdict, shadows[key], shadow_policy),
                    "weights": VERDICT_WEIGHTS,
                    "analysis": analysis_to_record(analysis),
                    "cards": [card.to_dict() for card in deck.for_owner(key)],
                    "market_cards": market_cards,
                    "data_status": statuses,
                    "llm_backend": settings.llm_backend,
                    "models": {
                        "analysis": settings.analysis_model,
                        "big_event": settings.big_event_model,
                        "fallbacks": settings.model_fallbacks,
                        "joker": settings.joker_model or settings.joker_backend,
                        "hermes": settings.hermes_model,
                    },
                    "usage": ledger.for_security(key),
                },
            )
            if book is not None:
                book.see(logged)
        for kind, payload in (("blind_audit", audit), ("common_risk", common)):
            if payload:
                store.append(
                    trade_date.isoformat(),
                    {
                        "type": kind, "schema": SCHEMA_VERSION, "run_id": run_id, "report_key": report_key,
                        "trade_date": trade_date.isoformat(), **payload,
                    },
                )

    # Decision lock: the verdicts just logged are fixed by hash before any editing.
    rid = note_report_id(spec.code, trade_date)
    locked_at = datetime.now(spec.tz).isoformat(timespec="seconds")
    locked_hash = lock_hash(rid, lock_rows_from(analyses))
    if not dry_run:
        store.append(trade_date.isoformat(), {
            "type": "decision_lock", "schema": SCHEMA_VERSION, "run_id": run_id, "report_key": report_key,
            "report_id": rid, "trade_date": trade_date.isoformat(), "lock_hash": locked_hash, "locked_at": locked_at,
        })

    # News and broadcasts are read only now, after the verdicts are locked: they explain the market, they never judge.
    news: Dict[str, Any] = {}
    if settings.stocknote_enabled and settings.news_enabled and settings.news_max_articles:
        desk = NewsDesk(load_registry(), llm, settings.analysis_model, ledger,
                        max_articles=settings.news_max_articles, keywords=load_profiles().keywords_for(spec.securities))
        previous = spec.previous_session(trade_date)
        since = datetime.combine(previous, time(15, 30), tzinfo=spec.tz)
        last_note = note_publish.ledger(state).get(note_report_id(spec.code, previous)) or {}
        if last_note.get("created"):  # its news ran up to that moment: do not carry it twice
            since = max(since, datetime.fromisoformat(last_note["created"]))
        desk.carried = note_publish.news_titles(settings.data_dir, note_report_id(spec.code, previous))
        news = desk.collect(since, now, [security.name for security in spec.securities])
    broadcast: Dict[str, Any] = {}
    tv_desk = None
    if settings.gemini_api_key:
        try:
            tv_desk = build_broadcast_desk(settings, llm, ledger, dry_run=dry_run)
            broadcast = tv_desk.run(trade_date, now, spec.securities, list(news.get("items", [])))
        except Exception as exc:  # reference material only: never fail the report
            logger.warning("Broadcast digest failed (ignored): %s", type(exc).__name__)
            broadcast = {"status": "failed", "notes": ["방송 요약 실패(보고서는 그대로 보냄)"]}

    # Forecast ledger: picks get an id, finished windows get an outcome, today's prices are kept.
    # Written after the lock; a failure here never stops the report.
    if book is not None:
        try:
            reader = next((p.reader for p in spec.providers_for(Topic.PRICE) if getattr(p, "reader", None)), None)
            done = forecast_ledger.update(
                book, spec.code, trade_date, spec.next_session(trade_date), run_id, ctx.collected_at,
                state.get("_frames", {}), broadcast, reader, basis=spec.session_label,
            )
            logger.info("Forecast ledger updated: %s", done)
        except Exception as exc:
            logger.error("Forecast ledger update failed: %s", type(exc).__name__)
            ops_notes.append("예측 원장 갱신 실패(보고서는 그대로 보냄)")

    messages = [render_header(spec, deck, trade_date, now, analyses, ops_notes, common)]
    for analysis in analyses:
        messages += render_stock(spec, deck, analysis, holding_text(broadcast, analysis.security))
    messages += broadcast_messages(broadcast, _esc)

    note: Dict[str, Any] = {}
    if settings.stocknote_enabled:
        note = build_note(
            spec, deck, trade_date, now, analyses, report_key=report_key, locked_at=locked_at,
            frames=state.get("_frames", {}), ops_notes=ops_notes, common_risk=common, news=news, broadcast=broadcast,
        )
        # The short edition (kante 2026-12-12): AI 의견 per holding and per pick, built after the lock.
        # A failure leaves the long edition, which is still complete.
        if settings.stocknote_seodang:
            try:
                note["digest"] = note_digest.build(note, llm, settings.analysis_model, desk=tv_desk, ledger=ledger)
            except Exception as exc:
                logger.warning("Short edition failed (long edition sent): %s", type(exc).__name__)
                ops_notes.append("짧은 수첩을 만들지 못해 긴 수첩으로 보냄")

    outcome = RunOutcome(
        status="preview",
        trade_date=trade_date.isoformat(),
        messages=messages,
        analyses=analyses,
        usage=ledger.totals(),
        notes=ops_notes,
        note=note,
    )
    if dry_run:
        if note:
            outcome.note_html = render_html(note)
        return outcome

    files: Optional[note_publish.NoteFiles] = None
    entry: Dict[str, Any] = {}
    if note:
        files = note_publish.make_files(note, settings.data_dir, locked_hash, seodang_script=settings.stocknote_seodang)
        entry = note_publish.record(state, note, files, settings.data_dir, now)
        ops_notes += files.problems

    if on_time and not force:
        _wait_for_send_time(spec, settings.send_time, trade_date)

    delivery_format = "text"
    remaining = messages
    if files is not None and files.pdf_path is not None and not entry.get("telegram"):
        # The short summary first, then the PDF. If the PDF fails, the rest goes as text.
        if not sender.send_pending(messages[:1]):
            remaining = messages[1:]
            if sender.send_document(str(files.pdf_path), note_publish.caption(note)):
                delivery_format, remaining = "pdf", []
    unsent = sender.send_pending(remaining) if remaining else []
    sent = not unsent
    if note and sent:
        entry["telegram"] = datetime.now(spec.tz).isoformat(timespec="seconds")
    notion_page = None
    if note and files is not None:
        notion_page = note_publish.save_to_notion(entry, note, archive, settings.data_dir)
    outcome.delivery_format = delivery_format
    sent_at = datetime.now(spec.tz).isoformat(timespec="seconds")
    if unsent:
        # Keep what is left and deliver it at the next run instead of analyzing again.
        store.save_outbox(report_key, [LATE_NOTICE] + unsent, {"trade_date": trade_date.isoformat(), "run_id": run_id})
    store.append(
        trade_date.isoformat(),
        {
            "type": "delivery",
            "schema": SCHEMA_VERSION,
            "run_id": run_id,
            "report_key": report_key,
            "channel": "telegram",
            "ok": sent,
            "format": delivery_format,
            "note_id": note.get("report_id", ""),
            "notion_page": notion_page or "",
            "kept_for_resend": bool(unsent),
            "scheduled": f"{trade_date.isoformat()} {spec.report_time}",
            "sent_at": sent_at if sent else None,
            "usage_total": ledger.totals(),
            "llm_failed_attempts": llm_events,
            "ops_notes": ops_notes,
        },
    )
    for analysis in analyses:
        key = analysis.security.key
        last_verdicts[key] = {
            "date": trade_date.isoformat(),
            "verdict": analysis.verdict,
            "previous": analysis.previous_verdict,
        }
        if analysis.method in ("ai", "ai+debate"):
            issues[key] = {
                **analysis.issue,
                "verdict": analysis.verdict,
                "confidence": analysis.confidence,
                "outlook_5d": analysis.outlook_5d,
                "outlook_20d": analysis.outlook_20d,
            }
            pending.pop(key, None)
        elif analysis.day_level == GAP:
            pending[key] = "자료 누락 뒤 재확인"
        elif analysis.ai_not_run:
            pending[key] = "AI 분석 미실행 뒤 재분석"
    if sent:
        state.setdefault("sent", {})[report_key] = sent_at
        # Keep the sent ledger small.
        state["sent"] = dict(sorted(state["sent"].items())[-60:])
    store.save_state(state)
    outcome.status = "sent" if sent else "send_failed"
    if not sent:
        outcome.reason = "텔레그램 발송 실패(보관함, 다음 실행 때 다시 보냄)"
    logger.info("Change report %s finished: %s, tokens %s", report_key, outcome.status, ledger.totals())
    return outcome
