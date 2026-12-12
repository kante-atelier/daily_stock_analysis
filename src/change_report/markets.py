# -*- coding: utf-8 -*-
"""Market abstraction: everything market-specific lives in a MarketSpec.

Analysis, source check, report and logging never branch on the market. Adding
the US market means writing US providers and registering one more builder
here; nothing downstream changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .models import Security, Topic
from .providers.base import Provider
from .settings import Settings

# Order of the common question list. Stock topics are asked per security.
STOCK_TOPICS: Tuple[Topic, ...] = (
    Topic.PRICE,
    Topic.DISCLOSURE,
    Topic.MARKET_ALERT,
    Topic.INVESTOR_FLOW,
    Topic.SHORT_SELLING,
    Topic.CREDIT,
    Topic.CONSENSUS,
    Topic.RIGHTS_SCHEDULE,
    Topic.SECTOR,
)
MARKET_TOPICS: Tuple[Topic, ...] = (Topic.INDEX, Topic.MACRO)


@dataclass
class MarketSpec:
    code: str
    name: str
    timezone: str
    currency: str
    calendar: str  # exchange_calendars id
    report_time: str
    session_label: str
    session_note: str
    securities: List[Security] = field(default_factory=list)
    providers: List[Provider] = field(default_factory=list)  # priority order
    planned_notes: Dict[str, str] = field(default_factory=dict)  # topic -> why unsupported
    combined_close_time: str = ""  # HH:MM when the day's stock prices stop moving (KR: NXT close)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def providers_for(self, topic: Topic) -> List[Provider]:
        return [provider for provider in self.providers if provider.supports(topic)]

    def is_session(self, day: date) -> bool:
        return _calendar(self.calendar).is_session(day.isoformat())

    def previous_session(self, day: date) -> date:
        return _calendar(self.calendar).previous_session(day.isoformat()).date()

    def next_session(self, day: date) -> date:
        return _calendar(self.calendar).next_session(day.isoformat()).date()

    def session_offset(self, day: date, count: int) -> date:
        """The session ``count`` sessions after ``day`` (a session)."""
        return _calendar(self.calendar).session_offset(day.isoformat(), count).date()

    def last_session_on_or_before(self, day: date) -> date:
        return day if self.is_session(day) else _calendar(self.calendar).date_to_session(
            day.isoformat(), direction="previous"
        ).date()


def _calendar(name: str):
    import exchange_calendars

    return exchange_calendars.get_calendar(name)


def _build_kr(settings: Settings) -> MarketSpec:
    from .providers.kr_dart import DartProvider
    from .providers.kr_ecos import EcosProvider
    from .providers.kr_kind import KindProvider
    from .providers.kr_price import FdrPriceProvider, RegularSessionPriceProvider, YfinancePriceProvider
    from .providers.sector import SectorProvider
    from .tracking import load_profiles

    return MarketSpec(
        code="KR",
        name="한국",
        timezone="Asia/Seoul",
        currency="KRW",
        calendar="XKRX",
        report_time="20:30",
        session_label="KRX 정규장 종가 기준",
        session_note="종목 종가와 코스피는 모두 KRX 정규장(15:30) 값입니다. 거래량만 넥스트레이드(NXT, 20시 마감)를 합친 값입니다.",
        combined_close_time="20:00",
        securities=[Security(market="KR", code=code, name=name) for code, name in settings.watchlist],
        providers=[
            RegularSessionPriceProvider(),
            FdrPriceProvider(),
            YfinancePriceProvider(),
            DartProvider(settings.dart_api_key, related=load_profiles().related_companies()),
            KindProvider(),
            EcosProvider(settings.ecos_api_key),
            SectorProvider(load_profiles(), settings.eia_api_key,
                           customs_key=settings.data_go_kr_key, kosis_key=settings.kosis_api_key),
        ],
        planned_notes={
            Topic.INVESTOR_FLOW.value: "2단계(KIS 계좌 필요)",
            Topic.SHORT_SELLING.value: "2단계(KIS 계좌 필요)",
            Topic.CREDIT.value: "2단계(KIS 계좌 필요)",
            Topic.CONSENSUS.value: "무료로 쓸 수 있는 합법 경로 없음",
            Topic.RIGHTS_SCHEDULE.value: "다음 작업(공공데이터포털 키 필요)",
        },
    )


_BUILDERS: Dict[str, Callable[[Settings], MarketSpec]] = {"KR": _build_kr}


def register_market(code: str, builder: Callable[[Settings], MarketSpec]) -> None:
    """Plug in another market (e.g. ``US``) without touching downstream code."""
    _BUILDERS[code.upper()] = builder


def build_market(code: str, settings: Optional[Settings] = None) -> MarketSpec:
    key = code.upper()
    if key not in _BUILDERS:
        raise KeyError(f"Unknown market '{code}'. Registered: {sorted(_BUILDERS)}")
    return _BUILDERS[key](settings or Settings.from_env())
