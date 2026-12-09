# -*- coding: utf-8 -*-
"""Build note.json from a finished run.

Every number in the note comes from an evidence card (through the code-side
source check or a ``{{E4}}`` token) or from a chart computed by code. Text from
the AI is kept only when its raw form carries no digits of its own.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ..analysis import HOLD, StockAnalysis
from ..collector import EvidenceDeck
from ..formatting import format_value
from ..markets import STOCK_TOPICS, MarketSpec
from ..models import STATUS_LABEL_KO, TOPIC_LABEL_KO, EvidenceCard, market_key
from ..report import DISCLAIMER, WEEKDAYS_KO, fact_lines, joker_line, market_summary_lines, outlook_text, status_tag
from ..providers.kr_dart import RELATED_NOTE
from ..source_check import CheckedStatement
from ..tracking import Profiles, load_profiles
from . import charts, icons
from .glossary import Term, find_terms, load_glossary
from .lock import lock_hash
from .sources import ALLOWED, is_allowed, load_registry, status_of
from .tokens import stray_numbers

NOTE_SCHEMA = 1
NOTE_KIND = "DAILY"
NOTE_VERSION = 1


def report_id(market: str, trade_date: date, kind: str = NOTE_KIND, version: int = NOTE_VERSION) -> str:
    """Stable id: the same day always maps to the same note (used to stop double delivery)."""
    return f"{market}-{trade_date.isoformat()}-{kind}-V{version}"


def lock_rows_from(analyses: List[StockAnalysis]) -> List[Dict[str, Any]]:
    """The locked fields, taken straight from the logged analyses."""
    return [
        {
            "security": analysis.security.key,
            "verdict": analysis.verdict,
            "confidence": analysis.confidence if analysis.verdict != HOLD else "",
            "outlook_5d": analysis.outlook_5d,
            "outlook_20d": analysis.outlook_20d,
            "issue_id": str(analysis.issue.get("issue_id", "")),
        }
        for analysis in analyses
    ]


def _card(card: EvidenceCard, registry: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "id": card.card_id, "label": card.label, "value": format_value(card), "as_of": card.as_of,
        "source": card.source, "origin": card.origin, "url": card.source_url,
        "source_status": status_of(card.source, registry), "kind": card.kind,
    }


def _statements(items: List[CheckedStatement], problems: List[str], where: str,
                blocked: Optional[set] = None) -> List[Dict[str, Any]]:
    kept = []
    for item in items:
        if not item.ok:
            continue
        hidden = [card for card in item.cards if card in (blocked or set())]
        if hidden:
            problems.append(f"{where}: 허용되지 않은 출처의 카드({', '.join(hidden)})를 쓴 문장을 뺌")
            continue
        stray = stray_numbers(item.raw)
        if stray:
            problems.append(f"{where}: AI가 직접 쓴 숫자가 있어 뺌({', '.join(stray)})")
            continue
        kept.append({"text": item.text, "cards": list(item.cards)})
    return kept


def _badge(security, profiles: Profiles) -> Dict[str, str]:
    profile = profiles.get(security.code)
    return {"text": profile.mono or icons.default_monogram(security.name), "color": profile.color or "#4b5563"}


def _change(cards: List[EvidenceCard]) -> Dict[str, Any]:
    """Today's % change of the price card (value for colour, text from the card formatter)."""
    card = next((card for card in cards if card.metric == "change_pct" and card.value is not None), None)
    if card is None:
        return {"value": None, "text": "", "id": ""}
    return {"value": float(card.value), "text": format_value(card), "id": card.card_id}


def _tracking(cards: List[EvidenceCard], registry, profiles: Profiles, code: str) -> Dict[str, Any]:
    """Special tracking box: industry indicators, related-company filings, and what is not tracked yet."""
    picked = [card for card in cards
              if card.topic == "sector" or (card.kind == "event" and card.note.startswith(RELATED_NOTE))]
    return {"cards": [_card(card, registry) for card in picked],
            "untracked": [dict(item) for item in profiles.get(code).untracked]}


def _stock(spec: MarketSpec, deck: EvidenceDeck, analysis: StockAnalysis, registry, problems, excluded,
           frames: Dict[str, Any], profiles: Optional[Profiles] = None) -> Dict[str, Any]:
    security = analysis.security
    where = security.name
    cards = []
    for card in deck.for_owner(security.key):
        if is_allowed(card.source, registry):
            cards.append(card)
        else:
            excluded.append({"id": card.card_id, "source": card.source, "status": status_of(card.source, registry)})
    for card in deck.for_owner(market_key(spec.code)):
        if not is_allowed(card.source, registry) and all(item["id"] != card.card_id for item in excluded):
            excluded.append({"id": card.card_id, "source": card.source, "status": status_of(card.source, registry)})
    blocked = {item["id"] for item in excluded}
    changes = _statements(analysis.changes, problems, where, blocked)
    if not changes:
        # Code-written facts when the AI said nothing (or was not run).
        changes = [{"text": line, "cards": []} for line in fact_lines(cards)]
    status_bits = []
    for topic in STOCK_TOPICS:
        result = deck.status(security.key, topic)
        if result is not None:
            status_bits.append({"topic": TOPIC_LABEL_KO[topic], "status": STATUS_LABEL_KO[result.status],
                                "detail": result.detail})
    debate = {}
    if analysis.debate:
        debate = {
            "reason": analysis.debate_reason,
            "bull": _statements(analysis.debate.get("bull", []), problems, where, blocked),
            "bear": _statements(analysis.debate.get("bear", []), problems, where, blocked),
            "stronger_side": analysis.debate.get("stronger_side", ""),
        }
    chart = charts.relative_chart(frames.get(security.key), frames.get(market_key(spec.code)), security.name)
    return {
        # Locked fields (see lock.LOCKED_FIELDS)
        "security": security.key,
        "verdict": analysis.verdict,
        "confidence": analysis.confidence if analysis.verdict != HOLD else "",
        "outlook_5d": analysis.outlook_5d,
        "outlook_20d": analysis.outlook_20d,
        "issue_id": str(analysis.issue.get("issue_id", "")),
        # Display
        "name": security.name,
        "code": security.code,
        "status": status_tag(analysis),
        "outlook_text": (
            f"5거래일 {outlook_text(analysis.outlook_5d)} · 20거래일 {outlook_text(analysis.outlook_20d)}"
            if analysis.outlook_20d else ""
        ),
        "previous": analysis.previous_verdict if not analysis.carried_over else "",
        "flipped": analysis.flipped,
        "adjustments": list(analysis.adjustments),
        "fallbacks": list(analysis.fallbacks),
        "joker": joker_line(analysis.joker),
        "changes": changes,
        "hypotheses": _statements(analysis.hypotheses, problems, where, blocked),
        "risks": _statements(analysis.risks, problems, where, blocked),
        "counterpoints": _statements(analysis.counterpoints, problems, where, blocked),
        "invalidation": _statements(analysis.invalidation, problems, where, blocked),
        "debate": debate,
        "data_status": status_bits,
        "cards": [_card(card, registry) for card in cards],
        "chart": chart,
        "tracking": _tracking(cards, registry, profiles or Profiles(), security.code),
        "badge": _badge(security, profiles or Profiles()),
        "change": _change(cards),
    }


def _market_lines(spec: MarketSpec, deck: EvidenceDeck, registry) -> List[str]:
    blocked = {card.card_id for card in deck.for_owner(market_key(spec.code)) if not is_allowed(card.source, registry)}
    return [line for line in market_summary_lines(spec, deck)
            if not any(f"[{card_id}]" in line for card_id in blocked)]


def _market_mood(spec: MarketSpec, cards: List[EvidenceCard], frames: Dict[str, Any]) -> Dict[str, Any]:
    """증시 날씨 from the index card (rule in icons.MOOD_SCALE), plus the index sparkline."""
    change = _change(cards)
    close = next((card for card in cards if card.metric == "close" and card.value is not None), None)
    chart = charts.relative_chart(frames.get(market_key(spec.code)), frames.get(market_key(spec.code)), "지수")
    return {
        "mood": icons.mood_for(change["value"]),
        "index": {"label": close.label.split(" ")[0] if close else "", "value": format_value(close) if close else "",
                  "change": change, "spark": chart["series"][0]["values"] if chart else []},
    }


# Design tone of the day, by fixed rules (never by the AI). Writing stays the same; only the look changes.
TONE_BIG_INDEX, TONE_NOTABLE_INDEX = 2.0, 1.0  # |KOSPI daily change| %
TONE_BIG_STOCK, TONE_NOTABLE_STOCK = 7.0, 3.0  # |held stock daily change| %


def _day_tone(analyses: List[StockAnalysis], stocks: List[Dict[str, Any]], index_change: Optional[float]) -> Dict[str, Any]:
    big: List[str] = []
    notable: List[str] = []
    if index_change is not None:
        text = f"코스피 {index_change:+.2f}%"
        if abs(index_change) >= TONE_BIG_INDEX:
            big.append(text)
        elif abs(index_change) >= TONE_NOTABLE_INDEX:
            notable.append(text)
    for analysis, stock in zip(analyses, stocks):
        change = stock["change"]["value"]
        has_event = "새 공시·경보" in analysis.triggers
        loud = analysis.big_event or (change is not None and abs(change) >= TONE_BIG_STOCK)
        warm = (change is not None and abs(change) >= TONE_NOTABLE_STOCK) or stock["flipped"] or has_event
        parts = []
        if change is not None and abs(change) >= TONE_NOTABLE_STOCK:
            parts.append(stock["change"]["text"])
        if has_event:
            parts.append("중요 공시·경보" if analysis.big_event else "새 공시")
        if stock["flipped"]:
            parts.append("판정 바뀜")
        if loud and not parts:
            parts.append("큰 변화")
        reason = f"{stock['name']} " + " · ".join(parts) if parts else ""
        stock["alert"] = "big" if loud else ("notable" if warm else "")
        if reason:
            (big if loud else notable).append(reason)
    level = "big" if big else ("notable" if notable else "calm")
    return {"level": level, "reasons": list(dict.fromkeys(big + notable))}


def _texts(note: Dict[str, Any]) -> List[str]:
    texts = list(note["market"]["lines"])
    for stock in note["stocks"]:
        for key in ("changes", "hypotheses", "risks", "counterpoints", "invalidation"):
            texts += [item["text"] for item in stock[key]]
        texts += [card["label"] for card in stock["cards"]]
        texts.append(stock["status"])
    for item in note.get("news", {}).get("items", []):
        texts += [item["title"]] + list(item["summary"])
    return texts


def _glossary(note: Dict[str, Any], terms: List[Term], frames: Dict[str, Any]) -> Dict[str, Any]:
    found = find_terms(_texts(note), terms)
    short, long = [], []
    for term in found:
        if term.level == "long":
            item = term.to_dict()
            item["chart_data"] = None
            if term.chart == "bollinger":
                # Draw it for the first stock whose text uses the term.
                for stock in note["stocks"]:
                    stock_texts = [entry["text"] for key in ("changes", "hypotheses", "risks") for entry in stock[key]]
                    if find_terms(stock_texts, [term]):
                        item["chart_data"] = charts.bollinger_chart(frames.get(stock["security"]), stock["name"])
                        break
            long.append(item)
        else:
            short.append(term.to_dict())
    return {"short": short, "long": long}


def build_note(
    spec: MarketSpec,
    deck: EvidenceDeck,
    trade_date: date,
    cutoff: datetime,
    analyses: List[StockAnalysis],
    *,
    report_key: str,
    locked_at: str,
    frames: Optional[Dict[str, Any]] = None,
    ops_notes: Optional[List[str]] = None,
    common_risk: Optional[Dict[str, Any]] = None,
    glossary: Optional[List[Term]] = None,
    registry: Optional[Dict[str, Dict[str, Any]]] = None,
    news: Optional[Dict[str, Any]] = None,
    profiles: Optional[Profiles] = None,
) -> Dict[str, Any]:
    frames = frames or {}
    profiles = profiles if profiles is not None else load_profiles()
    registry = registry if registry is not None else load_registry()
    problems: List[str] = []
    excluded: List[Dict[str, Any]] = []
    rid = report_id(spec.code, trade_date)
    stocks = [_stock(spec, deck, analysis, registry, problems, excluded, frames, profiles) for analysis in analyses]
    market_cards = [card for card in deck.for_owner(market_key(spec.code)) if is_allowed(card.source, registry)]
    note: Dict[str, Any] = {
        "schema": NOTE_SCHEMA,
        "report_id": rid,
        "report_key": report_key,
        "market": {"code": spec.code, "lines": _market_lines(spec, deck, registry),
                   "cards": [_card(card, registry) for card in market_cards],
                   **_market_mood(spec, market_cards, frames)},
        "trade_date": trade_date.isoformat(),
        "weekday": WEEKDAYS_KO[trade_date.weekday()],
        "cutoff": cutoff.isoformat(timespec="minutes"),
        "session_label": spec.session_label,
        "session_note": spec.session_note,
        "stocks": stocks,
        "summary": {
            "verdicts": [
                {"name": stock["name"], "verdict": stock["verdict"], "confidence": stock["confidence"],
                 "status": stock["status"], "flipped": stock["flipped"], "badge": stock["badge"],
                 "change": stock["change"],
                 "spark": (stock["chart"] or {}).get("series", [{}])[0].get("values", []) if stock["chart"] else [],
                 "spark_base": (stock["chart"] or {}).get("series", [{}, {}])[1].get("values", []) if stock["chart"] else []}
                for stock in stocks
            ],
            "flipped": [stock["name"] for stock in stocks if stock["flipped"]],
        },
        "common_risk": common_risk or {},
        # Filled in later phases; the template shows nothing while these are empty.
        "news": {"status": (news or {}).get("status", "not_run"), "items": list((news or {}).get("items", []))},
        "broadcast": {"status": "not_ready", "items": []},
        "scorecard": {"status": "not_ready"},
        "ops_notes": list(ops_notes or []) + list((news or {}).get("notes", [])),
        "problems": problems,
        "excluded_cards": excluded,
        "disclaimer": DISCLAIMER,
    }
    note["tone"] = _day_tone(analyses, stocks, note["market"]["index"]["change"]["value"])
    for row, stock in zip(note["summary"]["verdicts"], stocks):
        row["alert"] = stock["alert"]
    note["glossary"] = _glossary(note, glossary if glossary is not None else load_glossary(), frames)
    used = sorted({card["source"] for stock in stocks for card in stock["cards"]}
                  | {card["source"] for card in note["market"]["cards"]})
    note["sources"] = [
        {"name": name, "status": status_of(name, registry), "use": registry.get(name, {}).get("use", ""),
         "url": registry.get(name, {}).get("terms_url", "")}
        for name in used if status_of(name, registry) == ALLOWED
    ]
    note["lock"] = {"hash": lock_hash(rid, stocks), "locked_at": locked_at}
    return note
