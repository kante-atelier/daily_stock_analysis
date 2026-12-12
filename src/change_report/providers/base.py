# -*- coding: utf-8 -*-
"""Provider contract shared by every market (KR now, US later)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from ..models import DataStatus, EvidenceCard, FetchResult, Security, Topic

ALLOWED = "허용"
UNCLEAR = "불명"
FORBIDDEN = "금지"


@dataclass(frozen=True)
class UsageRights:
    """What we may do with a source's data. Unclear AI input => link only."""

    personal_view: str = ALLOWED
    store: str = ALLOWED
    ai_input: str = ALLOWED
    telegram_self: str = ALLOWED
    redistribute: str = UNCLEAR
    basis: str = ""


@dataclass
class RunContext:
    """Facts about this run every provider needs."""

    market: str
    trade_date: date
    prev_trade_date: date
    cutoff: datetime  # timezone-aware information cutoff
    collected_at: str  # ISO string stamped on every card
    state: Dict[str, Any] = field(default_factory=dict)


class Provider:
    """Base class. Subclasses declare topics and implement ``fetch``."""

    name: str = "provider"
    rights: UsageRights = UsageRights()
    # Providers sharing a group return values with the same meaning (currency,
    # unit, adjustment), so one may stand in for another.
    equivalence_group: str = ""

    def supports(self, topic: Topic) -> bool:
        return False

    def fetch(self, topic: Topic, security: Optional[Security], ctx: RunContext) -> FetchResult:
        return FetchResult(topic=topic.value, status=DataStatus.UNSUPPORTED, provider=self.name)

    def original_text(self, card: EvidenceCard) -> Optional[str]:
        """Full original document behind an event card, or None when there is none."""
        return None

    def financial_cards(self, security: Security, report: EvidenceCard, state: Dict[str, Any]) -> List[EvidenceCard]:
        """Figures of a periodic report on one comparison basis, or [] when unavailable."""
        return []

    def _result(self, topic: Topic, status: DataStatus, cards=None, detail: str = "") -> FetchResult:
        return FetchResult(
            topic=topic.value, status=status, provider=self.name, cards=list(cards or []), detail=detail
        )
