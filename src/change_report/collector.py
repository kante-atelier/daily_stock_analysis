# -*- coding: utf-8 -*-
"""Ask every provider the common question list and build the evidence deck."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .markets import MARKET_TOPICS, STOCK_TOPICS, MarketSpec
from .models import DataStatus, EvidenceCard, FetchResult, Security, Topic, market_key
from .providers.base import ALLOWED, RunContext

logger = logging.getLogger(__name__)


@dataclass
class EvidenceDeck:
    """All cards of one run, numbered E1, E2, ... in a stable order."""

    cards: Dict[str, EvidenceCard] = field(default_factory=dict)
    # owner key -> topic -> FetchResult
    results: Dict[str, Dict[str, FetchResult]] = field(default_factory=dict)
    # doc id -> original text fetched in this run ("" = lookup failed)
    originals: Dict[str, str] = field(default_factory=dict)

    def add_result(self, owner: str, result: FetchResult) -> None:
        self.results.setdefault(owner, {})[result.topic] = result
        metric_to_id: Dict[str, str] = {}
        for card in result.cards:
            card.card_id = f"E{len(self.cards) + 1}"
            self.cards[card.card_id] = card
            metric_to_id[card.metric] = card.card_id
        for card in result.cards:
            # Derived cards name their inputs by metric; point them at card ids.
            card.inputs = [metric_to_id.get(name, name) for name in card.inputs]

    def add_cards(self, cards: List[EvidenceCard]) -> None:
        """Extra cards found after collection (verified extraction results)."""
        metric_to_id: Dict[str, str] = {}
        for card in cards:
            card.card_id = f"E{len(self.cards) + 1}"
            self.cards[card.card_id] = card
            metric_to_id[card.metric] = card.card_id
        for card in cards:
            card.inputs = [metric_to_id.get(name, name) for name in card.inputs]

    def for_owner(self, owner: str) -> List[EvidenceCard]:
        return [card for card in self.cards.values() if card.security == owner]

    def get(self, card_id: str) -> Optional[EvidenceCard]:
        return self.cards.get(card_id)

    def status(self, owner: str, topic: Topic) -> Optional[FetchResult]:
        return self.results.get(owner, {}).get(topic.value)


def _ask(spec: MarketSpec, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
    """First healthy answer wins. Fall back only within one equivalence group."""
    providers = spec.providers_for(topic)
    if not providers:
        return FetchResult(
            topic=topic.value,
            status=DataStatus.UNSUPPORTED,
            provider="",
            detail=spec.planned_notes.get(topic.value, ""),
        )
    first: Optional[FetchResult] = None
    group = providers[0].equivalence_group
    for index, provider in enumerate(providers):
        if index > 0 and (not group or provider.equivalence_group != group):
            continue  # a different meaning must not silently replace the primary
        try:
            result = provider.fetch(topic, security, ctx)
        except Exception as exc:  # a provider bug must not kill the report
            logger.exception("Provider %s crashed on %s", provider.name, topic.value)
            result = FetchResult(
                topic=topic.value, status=DataStatus.FETCH_FAILED, provider=provider.name, detail=type(exc).__name__
            )
        if provider.rights.ai_input != ALLOWED:
            # Rights unclear: keep the link, drop the numbers.
            for card in result.cards:
                card.value, card.unit, card.note = None, "EVENT", "권리 불명확: 원문 링크만 제공"
                card.text = card.text or card.label
        if result.healthy:
            if first is not None:
                result.fallback_from = first.provider
                logger.warning("Provider fallback on %s: %s -> %s", topic.value, first.provider, provider.name)
            return result
        first = first or result
    return first  # type: ignore[return-value]


def collect(spec: MarketSpec, ctx: RunContext) -> EvidenceDeck:
    deck = EvidenceDeck()
    owner = market_key(spec.code)
    for topic in MARKET_TOPICS:
        deck.add_result(owner, _ask(spec, topic, None, ctx))
    for security in spec.securities:
        for topic in STOCK_TOPICS:
            deck.add_result(security.key, _ask(spec, topic, security, ctx))
    return deck


def fetch_original(spec: MarketSpec, deck: EvidenceDeck, card: EvidenceCard) -> str:
    """Original document text behind an event card ("" when it cannot be read)."""
    if not card.doc_id:
        return ""
    if card.doc_id not in deck.originals:
        text = ""
        for provider in spec.providers:
            if provider.name == card.source:
                try:
                    text = provider.original_text(card) or ""
                except Exception as exc:  # a provider bug must not kill the report
                    logger.warning("Original text lookup crashed: %s", type(exc).__name__)
                break
        deck.originals[card.doc_id] = text
    return deck.originals[card.doc_id]
