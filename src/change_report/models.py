# -*- coding: utf-8 -*-
"""Core data types: securities, data states and evidence cards."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


class DataStatus(str, Enum):
    """Why a value is (or is not) there. Only OK and NO_EVENT are "healthy".

    The other four must never be turned into 0 or a neutral score.
    """

    OK = "ok"
    NO_EVENT = "no_event"
    UNSUPPORTED = "unsupported"
    NOT_PUBLISHED = "not_published"
    NO_PERMISSION = "no_permission"
    FETCH_FAILED = "fetch_failed"


STATUS_LABEL_KO = {
    DataStatus.OK: "정상 조회",
    DataStatus.NO_EVENT: "사건 없음",
    DataStatus.UNSUPPORTED: "미지원",
    DataStatus.NOT_PUBLISHED: "아직 미공표",
    DataStatus.NO_PERMISSION: "권한 없음",
    DataStatus.FETCH_FAILED: "조회 실패",
}


class Topic(str, Enum):
    """The common question list every market provider answers (or declines)."""

    PRICE = "price"
    INDEX = "index"
    DISCLOSURE = "disclosure"
    MARKET_ALERT = "market_alert"
    MACRO = "macro"
    INVESTOR_FLOW = "investor_flow"
    SHORT_SELLING = "short_selling"
    CREDIT = "credit"
    CONSENSUS = "consensus"
    RIGHTS_SCHEDULE = "rights_schedule"
    SECTOR = "sector"  # per-stock special tracking (industry indicators), see tracking_profile.json


TOPIC_LABEL_KO = {
    Topic.PRICE: "시세",
    Topic.INDEX: "지수",
    Topic.DISCLOSURE: "공시",
    Topic.MARKET_ALERT: "거래정지·시장경보",
    Topic.MACRO: "금리·환율",
    Topic.INVESTOR_FLOW: "투자자별 수급",
    Topic.SHORT_SELLING: "공매도",
    Topic.CREDIT: "신용·대차",
    Topic.CONSENSUS: "시장 컨센서스",
    Topic.RIGHTS_SCHEDULE: "배당·권리 일정",
    Topic.SECTOR: "업황 지표",
}

MARKET_WIDE = "MARKET"


@dataclass(frozen=True)
class Security:
    """One listed security. ``key`` (e.g. ``KR:005930``) is the display id."""

    market: str
    code: str
    name: str
    company_id: str = ""  # DART corp_code / SEC CIK, filled by providers
    share_class: str = "common"
    provider_codes: Dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.market}:{self.code}"


def market_key(market: str) -> str:
    return f"{market}:{MARKET_WIDE}"


@dataclass
class EvidenceCard:
    """One sourced fact. Numbers in the report come only from these cards."""

    security: str  # Security.key or market_key()
    topic: str
    metric: str
    label: str
    as_of: str  # YYYY-MM-DD the value refers to
    source: str
    origin: str = ""  # the real upstream behind a wrapper library
    source_url: str = ""
    value: Optional[float] = None
    unit: str = ""  # KRW | PT | PCT | SHARES | RATIO | KRW_PER_USD | EVENT
    signed: bool = False  # True when the sign carries a direction (changes)
    text: str = ""  # event title for EVENT cards
    period: str = ""
    published_at: str = ""  # ISO time, or date when the source has no time
    published_precision: str = "unknown"  # time | date | session_close | unknown
    collected_at: str = ""
    kind: str = "observed"  # observed | derived | event
    inputs: List[str] = field(default_factory=list)  # card ids for derived
    formula: str = ""
    doc_id: str = ""
    revision_of: str = ""
    category: str = ""
    stage: str = ""
    important: bool = False
    is_new: bool = True
    note: str = ""
    card_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FetchResult:
    """Provider answer for one topic and one security."""

    topic: str
    status: DataStatus
    provider: str
    cards: List[EvidenceCard] = field(default_factory=list)
    detail: str = ""
    fallback_from: str = ""  # primary provider that failed before this one answered

    @property
    def healthy(self) -> bool:
        return self.status in (DataStatus.OK, DataStatus.NO_EVENT)
