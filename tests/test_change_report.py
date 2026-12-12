# -*- coding: utf-8 -*-
"""Offline tests for the daily change report (src/change_report)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from src.change_report import llm as src_llm
from src.change_report import forecast_ledger, markets, prompts, runner, scoring, shadow_rules
from src.change_report.analysis import StockAnalyzer, build_user_prompt, triage
from src.change_report.event_cards import add_correction_cards, add_financial_background
from src.change_report.scoring import SCORING_EVENT, SCORING_VERSION, score_window, window_return
from src.change_report.hermes import momentum_baseline, verify_candidate
from src.change_report.joker import JokerBudget
from src.change_report.collector import collect
from src.change_report.llm import (
    ApiBudget, ClaudeChain, ClaudeCliLLM, CodexCliLLM, HermesLLM, LLMError, LLMResult, UsageLedger,
    build_claude, parse_prices,
)
from src.change_report.markets import MarketSpec, build_market, register_market
from src.change_report.models import DataStatus, EvidenceCard, FetchResult, Security, Topic, market_key
from src.change_report.providers.base import FORBIDDEN, Provider, RunContext, UsageRights
from src.change_report.providers.kr_dart import DartProvider, classify, split_correction
from src.change_report.providers.kr_ecos import EcosProvider
from src.change_report.providers.kr_kind import KindProvider
from src.change_report.providers.kr_price import FdrPriceProvider, RegularSessionPriceProvider
from src.change_report.settings import Settings, parse_watchlist
from src.change_report.source_check import check_statement
from src.change_report.store import Store
from src.change_report.telegram import TelegramSender, split_message

KST = ZoneInfo("Asia/Seoul")
TRADE_DATE = date(2026, 12, 8)  # Tuesday, KRX session
PREV_DATE = date(2026, 12, 7)
SAMSUNG = Security(market="KR", code="005930", name="삼성전자")
GS = Security(market="KR", code="078930", name="GS")


def make_ctx(state=None) -> RunContext:
    now = datetime(2026, 12, 8, 18, 0, tzinfo=KST)
    return RunContext(
        market="KR",
        trade_date=TRADE_DATE,
        prev_trade_date=PREV_DATE,
        cutoff=now,
        collected_at=now.isoformat(),
        state=state if state is not None else {},
    )


def price_frame(last_day="2026-12-08", closes=None, rows=30) -> pd.DataFrame:
    days = pd.bdate_range(end=last_day, periods=rows)
    closes = closes or [100.0] * (rows - 1) + [110.0]
    volumes = [1000.0] * (rows - 1) + [3000.0]
    return pd.DataFrame({"Close": closes, "Volume": volumes}, index=days)


class FakeResponse:
    def __init__(self, payload=None, text="", status_code=200, content=b""):
        self._payload, self.text, self.status_code, self.content = payload, text, status_code, content

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class StaticProvider(Provider):
    """Returns canned results per topic."""

    def __init__(self, name, answers, group="", rights=None):
        self.name, self._answers, self.equivalence_group = name, answers, group
        if rights is not None:
            self.rights = rights
        self.calls = []

    def supports(self, topic):
        return topic in self._answers

    def fetch(self, topic, security, ctx):
        self.calls.append((topic, security.key if security else None))
        return self._answers[topic](topic, security, ctx)


def price_answer(change_pct=10.0, status=DataStatus.OK):
    def answer(topic, security, ctx):
        if status != DataStatus.OK:
            return FetchResult(topic=topic.value, status=status, provider="fake")
        owner = security.key if security else market_key(ctx.market)
        common = dict(security=owner, topic=topic.value, source="fake", as_of=ctx.trade_date.isoformat())
        return FetchResult(
            topic=topic.value,
            status=DataStatus.OK,
            provider="fake",
            cards=[
                EvidenceCard(metric="close", label="종가", value=110.0, unit="KRW", **common),
                EvidenceCard(metric="change_pct", label="등락률", value=change_pct, unit="PCT", signed=True, **common),
            ],
        )

    return answer


def no_event(topic, security, ctx):
    return FetchResult(topic=topic.value, status=DataStatus.NO_EVENT, provider="fake")


def alert_answer(topic, security, ctx):
    card = EvidenceCard(
        security=security.key, topic=topic.value, metric="alert:x", label="거래정지", unit="EVENT", kind="event",
        text="매매거래정지", as_of=ctx.trade_date.isoformat(), source="fake", important=True,
    )
    return FetchResult(topic=topic.value, status=DataStatus.OK, provider="fake", cards=[card])


def fake_spec(securities=(SAMSUNG,), alert=no_event, change_pct=10.0, code="KR") -> MarketSpec:
    provider = StaticProvider(
        "fake",
        {
            Topic.PRICE: price_answer(change_pct),
            Topic.INDEX: price_answer(1.0),
            Topic.DISCLOSURE: no_event,
            Topic.MARKET_ALERT: alert,
        },
    )
    return MarketSpec(
        code=code, name="테스트", timezone="Asia/Seoul", currency="KRW", calendar="XKRX", report_time="18:00",
        session_label="정규장 종가 기준", session_note="애프터마켓 미반영",
        securities=[Security(market=code, code=s.code, name=s.name) for s in securities], providers=[provider],
        planned_notes={Topic.INVESTOR_FLOW.value: "2단계"},
    )


class ScriptedLLM:
    """Answers by role; records the calls it received."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def complete_json(self, *, role, model, system, user, schema):
        self.calls.append({"role": role, "model": model, "user": user})
        answer = self.answers[role]
        if isinstance(answer, Exception):
            raise answer
        data = answer(user) if callable(answer) else answer
        return LLMResult(data=data, model=model, usage={"input_tokens": 100, "output_tokens": 10})


def stmt(text, **claims):
    return {"text": text, "claims": [{"card": card, "direction": direction} for card, direction in claims.items()]}


_OUTLOOK = {"상승": "높음", "하락": "낮음", "중립": "비슷함", "보류": "판단 보류"}


def analyst_answer(verdict="상승", key_cards=("E4",), changes=None, confidence="보통", risks=None):
    return {
        "changes": changes or [stmt("종가는 {E3}, 등락률은 {E4}였다.", E3="none", E4="up")],
        "hypotheses": [],
        "risks": risks or [],
        "outlook_5d": _OUTLOOK[verdict],
        "outlook_20d": _OUTLOOK[verdict],
        "confidence": confidence,
        "key_cards": list(key_cards),
        "invalidation": [stmt("등락률({E4})이 다시 내리면 버린다.", E4="none")],
    }


def reviewer_answer(lean="상승"):
    return {"against_bull": [stmt("지수도 {E2} 움직였다.", E2="up")], "against_bear": [], "lean": lean}


def analyze(spec, llm, settings=None, previous=""):
    deck = collect(spec, make_ctx())
    settings = settings or Settings(debate_mode="off")
    analyzer = StockAnalyzer(spec, settings, llm, UsageLedger())
    return analyzer.analyze(spec.securities[0], deck, TRADE_DATE, previous), deck


# -- source check --------------------------------------------------------------
def test_source_check_inserts_numbers_from_cards():
    deck = collect(fake_spec(), make_ctx())
    checked = check_statement(
        stmt("종가는 {E3}, 등락률은 {E4}였다.", E3="none", E4="up"), deck, {"KR:005930", "KR:MARKET"}, TRADE_DATE
    )
    assert checked.ok
    assert checked.text == "종가는 110원[E3], 등락률은 +10.00%[E4]였다."


@pytest.mark.parametrize(
    "statement, problem",
    [
        (stmt("종가는 110원이었다. {E3}", E3="none"), "AI가 숫자를 직접 씀"),
        (stmt("등락률 {E4}로 내렸다.", E4="down"), "방향(down)"),
        (stmt("종가 {E3}가 올랐다.", E3="up"), "방향(up)"),
        (stmt("없는 카드 {E99}", E99="none"), "없는 카드"),
        (stmt("근거 없이 좋아 보인다."), "근거 카드 없음"),
    ],
)
def test_source_check_rejects_bad_statements(statement, problem):
    deck = collect(fake_spec(), make_ctx())
    checked = check_statement(statement, deck, {"KR:005930", "KR:MARKET"}, TRADE_DATE)
    assert not checked.ok
    assert any(problem in item for item in checked.problems)


def test_source_check_rejects_other_company_and_future_cards():
    deck = collect(fake_spec(securities=(SAMSUNG, GS)), make_ctx())
    gs_card = next(card for card in deck.for_owner("KR:078930") if card.metric == "close")
    other = check_statement(
        stmt(f"종가 {{{gs_card.card_id}}}", **{gs_card.card_id: "none"}), deck, {"KR:005930", "KR:MARKET"}, TRADE_DATE
    )
    assert any("다른 회사" in item for item in other.problems)
    gs_card.as_of = "2026-12-09"
    future = check_statement(
        stmt(f"종가 {{{gs_card.card_id}}}", **{gs_card.card_id: "none"}), deck, {"KR:078930"}, TRADE_DATE
    )
    assert any("정보 마감 이후" in item for item in future.problems)


# -- providers -----------------------------------------------------------------
def test_price_provider_builds_cards_and_derived_inputs():
    spec = fake_spec()
    spec.providers = [RegularSessionPriceProvider(reader=lambda symbol, start, end: price_frame())]
    deck = collect(spec, make_ctx())
    cards = {card.metric: card for card in deck.for_owner("KR:005930")}
    assert cards["close"].value == 110.0 and cards["close"].as_of == "2026-12-08"
    assert cards["change_pct"].value == pytest.approx(10.0)
    assert cards["change_pct"].inputs == [cards["close"].card_id, cards["prev_close"].card_id]
    assert cards["volume_ratio"].value == pytest.approx(3.0)
    assert cards["close"].origin.startswith("KRX 정규장 종가")


def test_price_provider_stale_or_empty_is_never_ok():
    ctx = make_ctx()
    stale = FdrPriceProvider(reader=lambda *args: price_frame(last_day="2026-12-07"))
    assert stale.fetch(Topic.PRICE, SAMSUNG, ctx).status == DataStatus.NOT_PUBLISHED
    empty = FdrPriceProvider(reader=lambda *args: pd.DataFrame())
    assert empty.fetch(Topic.PRICE, SAMSUNG, ctx).status == DataStatus.FETCH_FAILED

    def boom(*args):
        raise ConnectionError("down")

    assert FdrPriceProvider(reader=boom).fetch(Topic.PRICE, SAMSUNG, ctx).status == DataStatus.FETCH_FAILED


def test_dart_classify_and_correction():
    assert classify("주요사항보고서(유상증자결정)") == ("증자·감자", True, "결정")
    assert classify("자기주식취득결과보고서") == ("자사주", True, "완료")
    assert classify("연결재무제표기준영업(잠정)실적(공정공시)")[0] == "잠정실적"
    assert classify("분기보고서 (2026.09)") == ("정기보고서", False, "")
    assert split_correction("[기재정정]주요사항보고서(유상증자결정)") == (True, "주요사항보고서(유상증자결정)")
    assert split_correction("주요사항보고서(유상증자결정)")[0] is False


def dart_get(payload):
    def get(url, params=None, timeout=None):
        return FakeResponse(payload=payload)

    return get


def test_dart_new_filings_and_correction_link():
    rows = [
        {"rcept_no": "20261201000001", "report_nm": "주요사항보고서(유상증자결정)", "rcept_dt": "20261201", "flr_nm": "삼성전자"},
        {"rcept_no": "20261208000002", "report_nm": "[기재정정]주요사항보고서(유상증자결정)", "rcept_dt": "20261208", "flr_nm": "삼성전자"},
        {"rcept_no": "20261208000003", "report_nm": "임원ㆍ주요주주특정증권등소유상황보고서", "rcept_dt": "20261208", "flr_nm": "홍길동"},
    ]
    state = {"dart_corp_codes": {"005930": "00126380"}}
    provider = DartProvider("key", http_get=dart_get({"status": "000", "list": rows}))
    result = provider.fetch(Topic.DISCLOSURE, SAMSUNG, make_ctx(state))
    assert result.status == DataStatus.OK
    assert [card.doc_id for card in result.cards] == ["20261208000002", "20261208000003"]
    correction = result.cards[0]
    assert correction.revision_of == "20261201000001" and correction.important and correction.stage == "결정"
    assert correction.source_url.endswith("rcpNo=20261208000002")
    # Same-day re-run reports the same filings; the next day they are no longer new.
    again = provider.fetch(Topic.DISCLOSURE, SAMSUNG, make_ctx(state))
    assert len(again.cards) == 2
    next_day = make_ctx(state)
    next_day.trade_date, next_day.prev_trade_date = date(2026, 12, 9), TRADE_DATE
    assert provider.fetch(Topic.DISCLOSURE, SAMSUNG, next_day).status == DataStatus.NO_EVENT


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"status": "013", "message": "조회된 데이타가 없습니다."}, DataStatus.NO_EVENT),
        ({"status": "010", "message": "등록되지 않은 키입니다."}, DataStatus.NO_PERMISSION),
        ({"status": "020", "message": "요청 제한을 초과하였습니다."}, DataStatus.FETCH_FAILED),
    ],
)
def test_dart_status_mapping(payload, expected):
    state = {"dart_corp_codes": {"005930": "00126380"}}
    provider = DartProvider("key", http_get=dart_get(payload))
    assert provider.fetch(Topic.DISCLOSURE, SAMSUNG, make_ctx(state)).status == expected


def test_dart_without_key_is_no_permission():
    assert DartProvider("").fetch(Topic.DISCLOSURE, SAMSUNG, make_ctx()).status == DataStatus.NO_PERMISSION


# Shape of the real KIND list fragments (checked 2026-12-09): the header text
# lives in the table's summary attribute and names are followed by icon tags.
KIND_PAGE = '<table class="list" summary="번호, 종목명, 사유"><thead><tr id="title-contents"></tr></thead>{rows}</table>'


def kind_post(pages):
    def post(url, data=None, headers=None, timeout=None):
        key = data.get("menuIndex") or data["method"]
        return FakeResponse(text=pages.get(key, KIND_PAGE.format(rows="")))

    return post


def test_kind_exact_name_match_and_hit():
    rows = "<tr><td>1</td><td><a href='#'>GS건설</a></td><td>풍문</td></tr>"
    provider = KindProvider(http_post=kind_post({"searchTradingHaltIssueSub": KIND_PAGE.format(rows=rows)}))
    assert provider.fetch(Topic.MARKET_ALERT, GS, make_ctx()).status == DataStatus.NO_EVENT
    rows = "<tr><td>1</td><td><a href='#'>GS</a></td><td>풍문</td></tr>"
    provider = KindProvider(http_post=kind_post({"searchTradingHaltIssueSub": KIND_PAGE.format(rows=rows)}))
    result = provider.fetch(Topic.MARKET_ALERT, GS, make_ctx())
    assert result.status == DataStatus.OK and result.cards[0].category == "매매거래정지"


def test_kind_released_warnings_are_ignored_and_halt_query_uses_all_markets():
    name = "<td title='GS'><img alt='유가증권'> <a onclick=\"companysummary_open('07893')\"> GS</a> <img alt='저PBR'> </td>"
    released = f"<tr><td>2</td>{name}<td>2026-11-09</td><td>2026-11-10</td><td>2026-11-24</td></tr>"
    active = f"<tr><td>1</td>{name}<td>2026-12-02</td><td>2026-12-03</td><td>-</td></tr>"
    sent = []

    def post(url, data=None, headers=None, timeout=None):
        sent.append(data)
        return kind_post({"2": KIND_PAGE.format(rows=released), "3": KIND_PAGE.format(rows=active)})(url, data=data)

    result = KindProvider(http_post=post).fetch(Topic.MARKET_ALERT, GS, make_ctx())
    assert [card.category for card in result.cards] == ["투자위험"]
    halt_query = next(data for data in sent if data["method"] == "searchTradingHaltIssueSub")
    assert halt_query["marketType"] == "0"


def test_kind_unexpected_page_fails_closed():
    provider = KindProvider(http_post=kind_post({"searchTradingHaltIssueSub": "<html>점검 중</html>"}))
    result = provider.fetch(Topic.MARKET_ALERT, GS, make_ctx())
    assert result.status == DataStatus.FETCH_FAILED and "매매거래정지" in result.detail


def test_ecos_cards_and_auth_error():
    def get(url, timeout=None):
        if "/731Y001/" in url:
            rows = [
                {"TIME": "20261207", "DATA_VALUE": "1,430.5"},
                {"TIME": "20261208", "DATA_VALUE": "1,425.0"},
            ]
            return FakeResponse(payload={"StatisticSearch": {"row": rows}})
        return FakeResponse(payload={"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}})

    result = EcosProvider("key", http_get=get).fetch(Topic.MACRO, None, make_ctx())
    cards = {card.metric: card for card in result.cards}
    assert result.status == DataStatus.OK
    assert cards["usdkrw"].value == 1425.0 and cards["usdkrw_change"].value == pytest.approx(-5.5)
    assert "기준금리" in result.detail

    def denied(url, timeout=None):
        return FakeResponse(payload={"RESULT": {"CODE": "INFO-100", "MESSAGE": "인증키가 유효하지 않습니다."}})

    assert EcosProvider("bad", http_get=denied).fetch(Topic.MACRO, None, make_ctx()).status == DataStatus.NO_PERMISSION


# -- collector / market abstraction ---------------------------------------------
def test_collector_falls_back_only_within_equivalence_group():
    def failed(topic, security, ctx):
        return FetchResult(topic=topic.value, status=DataStatus.FETCH_FAILED, provider="a")

    spec = fake_spec()
    primary = StaticProvider("a", {Topic.PRICE: failed}, group="g")
    other_meaning = StaticProvider("b", {Topic.PRICE: price_answer()}, group="different")
    same_meaning = StaticProvider("c", {Topic.PRICE: price_answer()}, group="g")
    spec.providers = [primary, other_meaning, same_meaning]
    deck = collect(spec, make_ctx())
    assert deck.status("KR:005930", Topic.PRICE).status == DataStatus.OK
    assert other_meaning.calls == [] and same_meaning.calls
    spec.providers = [primary, other_meaning]
    assert collect(spec, make_ctx()).status("KR:005930", Topic.PRICE).status == DataStatus.FETCH_FAILED


def test_unsupported_topics_are_marked_not_zeroed():
    deck = collect(fake_spec(), make_ctx())
    flow = deck.status("KR:005930", Topic.INVESTOR_FLOW)
    assert flow.status == DataStatus.UNSUPPORTED and flow.detail == "2단계" and flow.cards == []


def test_unclear_ai_rights_keep_link_only():
    spec = fake_spec()
    spec.providers = [StaticProvider("x", {Topic.PRICE: price_answer()}, rights=UsageRights(ai_input=FORBIDDEN))]
    cards = collect(spec, make_ctx()).for_owner("KR:005930")
    assert all(card.value is None and card.unit == "EVENT" for card in cards)


def test_kr_market_builds_with_default_watchlist():
    settings = Settings(watchlist=parse_watchlist("005930:삼성전자, 000660:SK하이닉스,078930"))
    spec = build_market("kr", settings)
    assert [s.key for s in spec.securities] == ["KR:005930", "KR:000660", "KR:078930"]
    assert spec.is_session(TRADE_DATE) and not spec.is_session(date(2026, 12, 25))
    assert spec.previous_session(date(2026, 12, 7)) == date(2026, 12, 4)
    assert spec.last_session_on_or_before(date(2026, 12, 6)) == date(2026, 12, 4)
    assert spec.providers_for(Topic.INVESTOR_FLOW) == []


# -- verdict rules ---------------------------------------------------------------
REVIEW_ON = dict(debate_mode="conditional", max_debates_per_day=0)  # reviewer runs, debate never


def test_verdict_kept_when_key_evidence_passes():
    llm = ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer()})
    analysis, _ = analyze(fake_spec(), llm, Settings(**REVIEW_ON))
    assert (analysis.outlook_5d, analysis.outlook_20d) == ("높음", "높음")
    assert analysis.issue == {"issue_id": "KR:005930|2026-12-08", "issued_on": "2026-12-08", "expires_on": "2027-01-08"}
    assert analysis.invalidation[0].text == "등락률(+10.00%[E4])이 다시 내리면 버린다."
    assert (analysis.verdict, analysis.confidence, analysis.key_cards) == ("상승", "보통", ["E4"])
    assert analysis.counterpoints[0].text == "지수도 +1.00%[E2] 움직였다."
    assert [call["role"] for call in llm.calls] == ["analyst", "reviewer"]
    # The reviewer never sees the analyst's conclusion.
    assert llm.calls[1]["user"] == llm.calls[0]["user"] and "상승" not in llm.calls[1]["user"]


def test_verdict_held_when_key_evidence_fails_source_check():
    bad = analyst_answer(changes=[stmt("등락률은 {E4}로 크게 내렸다.", E4="down")])
    analysis, _ = analyze(fake_spec(), ScriptedLLM({"analyst": bad, "reviewer": reviewer_answer()}))
    assert analysis.verdict == "보류" and analysis.proposed_verdict == "상승"
    assert analysis.changes == [] and len(analysis.dropped) == 1
    assert any("핵심 근거" in note for note in analysis.adjustments)


def test_partial_key_loss_lowers_confidence():
    answer = analyst_answer(key_cards=("E4", "E3"), changes=[stmt("등락률은 {E4}였다.", E4="up")])
    analysis, _ = analyze(fake_spec(), ScriptedLLM({"analyst": answer, "reviewer": reviewer_answer()}))
    assert (analysis.verdict, analysis.confidence, analysis.key_cards) == ("상승", "낮음", ["E4"])


def test_opposite_review_without_debate_becomes_neutral():
    llm = ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer("하락")})
    analysis, _ = analyze(fake_spec(), llm, Settings(**REVIEW_ON))
    assert (analysis.verdict, analysis.confidence, analysis.outlook_20d) == ("중립", "낮음", "비슷함")


def test_default_mode_calls_claude_once_without_reviewer_or_judge():
    llm = ScriptedLLM({"analyst": analyst_answer()})
    analysis, _ = analyze(fake_spec(), llm, Settings())
    assert [call["role"] for call in llm.calls] == ["analyst"] and analysis.method == "ai"
    assert Settings().debate_mode == "off"


def test_market_alert_forces_hold():
    llm = ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer()})
    analysis, _ = analyze(fake_spec(alert=alert_answer), llm)
    assert analysis.verdict == "보류"


def test_hold_and_conditions_for_another_outlook_are_not_shown_together():
    # 2026-12-11 S-Oil: 보류 while the condition said "'비슷함' 판단을 버립니다".
    held = analyst_answer("보류")
    held["invalidation"] = [stmt("등락률({E4})이 크게 벌어지면 '비슷함' 판단을 버립니다.", E4="none")]
    analysis, _ = analyze(fake_spec(), ScriptedLLM({"analyst": held}))
    assert analysis.verdict == "보류" and analysis.invalidation == []
    assert any("보류 판정" in note for note in analysis.adjustments)
    rising = analyst_answer("상승")
    rising["invalidation"] = [stmt("등락률({E4})이 식으면 '비슷함' 판단을 버립니다.", E4="none"),
                              stmt("등락률({E4})이 다시 내리면 버린다.", E4="none")]
    analysis, _ = analyze(fake_spec(), ScriptedLLM({"analyst": rising}))
    assert analysis.verdict == "상승" and [item.raw for item in analysis.invalidation] == ["등락률({E4})이 다시 내리면 버린다."]


def test_llm_failure_and_missing_key_hold_verdict():
    failing = ScriptedLLM({"analyst": LLMError("boom")})
    analysis, _ = analyze(fake_spec(), failing)
    assert (analysis.verdict, analysis.method) == ("보류", "failed")
    analysis, _ = analyze(fake_spec(), None)
    assert (analysis.verdict, analysis.method) == ("보류", "facts_only")


def debate_answers(judge_verdict="하락"):
    return {
        "analyst": analyst_answer(),
        "reviewer": reviewer_answer("하락"),
        "debate_bull_r1": {"points": [stmt("등락률 {E4}", E4="up")]},
        "debate_bear_r1": {"points": [stmt("지수 대비 과열, 등락률 {E4}", E4="up")]},
        "debate_bull_r2": {"rebuttal": []},
        "debate_bear_r2": {"rebuttal": []},
        "judge": {
            "agreed_facts": [stmt("등락률은 {E4}였다.", E4="up")],
            "reasoning": [stmt("하루 움직임 {E4}만으로는 부족하다.", E4="none")],
            "stronger_side": "하락 측",
            "verdict": judge_verdict,
            "confidence": "보통",
            "key_cards": ["E4"],
            "invalidation": [stmt("등락률({E4})이 식으면 버린다.", E4="none")],
        },
    }


def test_conditional_debate_runs_on_conflict_with_daily_cap():
    settings = Settings(debate_mode="conditional", max_debates_per_day=1, judge_model="judge-model")
    spec = fake_spec(securities=(SAMSUNG, GS))
    llm = ScriptedLLM(debate_answers())
    deck = collect(spec, make_ctx())
    analyzer = StockAnalyzer(spec, settings, llm, UsageLedger())
    first = analyzer.analyze(spec.securities[0], deck, TRADE_DATE)
    assert (first.verdict, first.method, first.debate_reason) == ("하락", "ai+debate", "분석과 독립 검토가 정반대")
    assert first.debate["shared_cards"] == ["E4"]
    judge_call = next(call for call in llm.calls if call["role"] == "judge")
    assert judge_call["model"] == "judge-model" and "E4" in judge_call["user"]
    # Second stock the same day: cap reached, falls back to the no-debate rule.
    llm.answers["analyst"] = analyst_answer(key_cards=("E6",), changes=[stmt("등락률 {E6}", E6="up")])
    llm.answers["reviewer"] = {"against_bull": [], "against_bear": [], "lean": "하락"}
    second = analyzer.analyze(spec.securities[1], deck, TRADE_DATE)
    assert (second.verdict, second.method) == ("중립", "ai")


def test_debate_all_mode_and_flip_trigger():
    settings = Settings(debate_mode="all")
    analysis, _ = analyze(fake_spec(), ScriptedLLM(debate_answers("상승")), settings)
    assert analysis.method == "ai+debate" and analysis.debate_reason == "전 종목 토론 설정"
    answers = debate_answers("상승")
    answers["reviewer"] = reviewer_answer("상승")
    settings = Settings(debate_mode="conditional")
    analysis, _ = analyze(fake_spec(), ScriptedLLM(answers), settings, previous="하락")
    assert analysis.debate_reason == "판정이 전일과 뒤집힘" and analysis.flipped


# -- runner ------------------------------------------------------------------------
class RecordingPost:
    def __init__(self, ok=True):
        self.ok, self.payloads = ok, []

    def __call__(self, url, json=None, timeout=None):
        self.payloads.append(json)
        return FakeResponse(payload={"ok": self.ok}, status_code=200 if self.ok else 400)


def run_once(tmp_path, post, now=None, force=False, dry_run=False, llm=None, spec=None, **kwargs):
    settings = kwargs.pop("settings", None) or Settings(
        data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off", hermes_enabled=False
    )
    settings.claude_bin = "definitely-not-installed-claude"  # never start a real CLI from tests
    llm = llm or ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer()})
    return runner.run(
        "KR",
        now=now or datetime(2026, 12, 8, 18, 5, tzinfo=KST),
        force=force,
        dry_run=dry_run,
        settings=settings,
        spec=spec or fake_spec(),
        llm=llm,
        sender=TelegramSender("t", "42", http_post=post),
        **kwargs,
    )


def test_run_sends_logs_and_dedupes(tmp_path):
    post = RecordingPost()
    outcome = run_once(tmp_path, post)
    assert outcome.status == "sent" and outcome.usage["input_tokens"] == 100
    assert all(payload["chat_id"] == "42" and payload["parse_mode"] == "HTML" for payload in post.payloads)
    header = post.payloads[0]["text"]
    assert "정규장 종가 기준 · 정보 마감 18:05 KST" in header and "삼성전자: <b>상승</b>" in header
    assert "+10.00%[E4]" in post.payloads[1]["text"] and "<blockquote expandable>" in post.payloads[1]["text"]

    store = Store(tmp_path)
    records = list(store.iter_records())
    assert [record["type"] for record in records] == ["verdict", "decision_lock", "delivery"]
    verdict = records[0]
    assert verdict["analysis"]["verdict"] == "상승" and verdict["close"] == 110.0
    assert verdict["cutoff"].startswith("2026-12-08T18:05") and verdict["usage"][0]["role"] == "analyst"
    assert records[2]["ok"] is True and records[2]["sent_at"] and records[2]["format"] == "text"
    assert store.verify_chain() == (True, [])

    # Same report is not sent twice.
    again = run_once(tmp_path, post)
    assert (again.status, again.reason) == ("skipped", "이미 발송함")
    # Next day the stored verdict is shown as "yesterday".
    flipped_llm = ScriptedLLM({"analyst": analyst_answer("중립", key_cards=()), "reviewer": reviewer_answer("중립")})
    next_day = run_once(tmp_path, post, now=datetime(2026, 12, 9, 18, 0, tzinfo=KST), llm=flipped_llm)
    assert next_day.analyses[0].previous_verdict == "상승" and next_day.analyses[0].flipped
    assert "판정이 바뀐 종목: 삼성전자" in next_day.messages[0]


def test_verdict_log_detects_tampering(tmp_path):
    run_once(tmp_path, RecordingPost())
    path = tmp_path / "verdicts" / "2026.jsonl"
    path.write_text(path.read_text(encoding="utf-8").replace('"verdict":"상승"', '"verdict":"하락"', 1), encoding="utf-8")
    ok, problems = Store(tmp_path).verify_chain()
    assert not ok and problems


def test_run_skips_holiday_and_open_session_unless_forced(tmp_path):
    post = RecordingPost()
    holiday = run_once(tmp_path, post, now=datetime(2026, 12, 25, 18, 0, tzinfo=KST))
    assert (holiday.status, holiday.reason) == ("skipped", "휴장일")
    early = run_once(tmp_path, post, now=datetime(2026, 12, 8, 10, 0, tzinfo=KST))
    assert (early.status, early.reason) == ("skipped", "장 마감 전")
    assert post.payloads == []
    forced = run_once(tmp_path, post, now=datetime(2026, 12, 8, 10, 0, tzinfo=KST), force=True, dry_run=True)
    assert forced.trade_date == "2026-12-07"


def test_dry_run_writes_nothing_and_failed_send_is_reported(tmp_path):
    post = RecordingPost()
    preview = run_once(tmp_path, post, dry_run=True)
    assert preview.status == "preview" and post.payloads == [] and not (tmp_path / "state.json").exists()
    failed = run_once(tmp_path, RecordingPost(ok=False))
    assert failed.status == "send_failed" and not failed.ok
    records = list(Store(tmp_path).iter_records())
    assert records[-1]["type"] == "delivery" and records[-1]["ok"] is False and records[-1]["sent_at"] is None
    # Kept locally; the next run delivers the kept report without analyzing again.
    assert len(list((tmp_path / "outbox").glob("*.json"))) == 1
    still_down = run_once(tmp_path, RecordingPost(ok=False), llm=ScriptedLLM({}))
    assert still_down.status == "send_failed" and "보관" in still_down.reason
    post = RecordingPost()
    recovered = run_once(tmp_path, post, llm=ScriptedLLM({}))
    assert (recovered.status, recovered.reason) == ("skipped", "이미 발송함")
    assert "지연 발송" in post.payloads[0]["text"] and "삼성전자" in post.payloads[1]["text"]
    assert list((tmp_path / "outbox").glob("*.json")) == []
    records = list(Store(tmp_path).iter_records())
    assert records[-1]["type"] == "delivery" and records[-1]["resent"] is True
    assert [record["type"] for record in records].count("verdict") == 1


def test_broadcast_digest_is_attached_after_verdict_is_logged(tmp_path, monkeypatch):
    seen = {}

    class FakeDesk:
        def run(self, trade_date, now, securities, news=None):
            seen["logged_first"] = [record["type"] for record in Store(tmp_path).iter_records()]
            return {
                "status": "ok", "date": trade_date.isoformat(), "notes": [],
                "overview": {"common": ["반도체 주도"], "split": [], "numbers": []},
                "holdings": {"KR:005930": [{"program": "방송 A", "speaker": "김", "affiliation": "", "stance": "긍정",
                                            "summary": "긍정 의견", "basis": "", "time": "", "link": ""}]},
                "picks": {"today": [], "repeated": [], "warnings": []},
                "programs": [],
            }

    monkeypatch.setattr(runner, "build_broadcast_desk", lambda settings, llm, ledger, dry_run=False: FakeDesk())
    monkeypatch.setattr(note_publish, "html_to_pdf", lambda *args, **kwargs: None)
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=False, gemini_api_key="k")
    llm = ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer()})
    outcome = run_once(tmp_path, RecordingPost(), llm=llm, settings=settings)
    assert seen["logged_first"] == ["verdict", "decision_lock"]
    assert "참고: 방송 의견" in outcome.messages[1] and "방송 A" in outcome.messages[1]
    assert "오늘의 방송" in outcome.messages[-1] and "반도체 주도" in outcome.messages[-1]
    assert outcome.note["broadcast"]["status"] == "ok"
    assert outcome.note["stocks"][0]["broadcast"]["mentions"][0]["program"] == "방송 A"
    assert all("방송" not in call["user"] for call in llm.calls)


def test_another_market_plugs_in_without_downstream_changes(tmp_path):
    us_security = Security(market="US", code="AAPL", name="Apple")
    register_market("US", lambda settings: fake_spec(securities=(us_security,), code="US"))
    try:
        spec = build_market("US", Settings())
        outcome = run_once(tmp_path, RecordingPost(), spec=spec)
    finally:
        markets._BUILDERS.pop("US", None)
    assert outcome.status == "sent" and outcome.analyses[0].security.key == "US:AAPL"
    assert outcome.messages[0].startswith("<b>🧙 멀린 · [US] 변화 보고서")
    assert json.dumps(list(Store(tmp_path).iter_records())[0]["security"]) == '"US:AAPL"'


def test_missed_report_is_caught_up_at_next_run(tmp_path):
    post = RecordingPost()
    assert run_once(tmp_path, post, now=datetime(2026, 12, 8, 18, 5, tzinfo=KST)).status == "sent"
    # The computer slept through the Dec 9 report; next run is the morning of Dec 10.
    late = run_once(tmp_path, post, now=datetime(2026, 12, 10, 9, 0, tzinfo=KST))
    assert (late.status, late.trade_date) == ("sent", "2026-12-09")
    assert "정보 마감 2026-12-10 09:00 KST" in late.messages[0]
    again = run_once(tmp_path, post, now=datetime(2026, 12, 10, 9, 30, tzinfo=KST))
    assert (again.status, again.reason) == ("skipped", "장 마감 전")


# -- LLM backends ------------------------------------------------------------------
class FakeCompleted:
    def __init__(self, stdout, returncode=0):
        self.stdout, self.returncode = stdout, returncode


def cli_envelope(**overrides):
    envelope = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "",
        "structured_output": {"lean": "중립"},
        "usage": {"input_tokens": 12, "output_tokens": 3, "cache_read_input_tokens": 5},
        "modelUsage": {"claude-sonnet-5-5": {}},
    }
    envelope.update(overrides)
    return json.dumps(envelope, ensure_ascii=False)


def test_claude_cli_backend_uses_subscription_login_and_schema(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-not-reach-cli")
    seen = {}

    def run(argv, input=None, capture_output=None, text=None, timeout=None, env=None):
        seen.update(argv=argv, input=input, env=env)
        return FakeCompleted(cli_envelope())

    llm = ClaudeCliLLM("claude", run=run)
    result = llm.complete_json(
        role="reviewer", model="claude-sonnet-5-5", system="시스템", user="사용자", schema={"type": "object"}
    )
    argv = seen["argv"]
    assert result.data == {"lean": "중립"} and result.model == "claude-sonnet-5-5"
    assert result.usage["input_tokens"] == 12 and result.usage["cache_read_input_tokens"] == 5
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
    assert argv[argv.index("--system-prompt") + 1] == "시스템" and seen["input"] == "사용자"
    assert argv[argv.index("--tools") + 1] == "" and "--no-session-persistence" in argv
    assert json.loads(argv[argv.index("--json-schema") + 1]) == {"type": "object"}
    # The API key is withheld so the CLI uses the subscription login, not per-token billing.
    assert "ANTHROPIC_API_KEY" not in seen["env"]


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        cli_envelope(is_error=True, result="Authentication error"),
        cli_envelope(subtype="error_max_structured_output_retries"),
        cli_envelope(structured_output=None, result="그냥 문장"),
    ],
)
def test_claude_cli_backend_errors_become_llm_errors(stdout):
    llm = ClaudeCliLLM("claude", run=lambda *args, **kwargs: FakeCompleted(stdout))
    with pytest.raises(LLMError):
        llm.complete_json(role="analyst", model="m", system="s", user="u", schema={})


def test_claude_cli_backend_accepts_json_in_result_text():
    stdout = cli_envelope(structured_output=None, result='{"lean": "상승"}')
    llm = ClaudeCliLLM("claude", run=lambda *args, **kwargs: FakeCompleted(stdout))
    assert llm.complete_json(role="r", model="m", system="s", user="u", schema={}).data == {"lean": "상승"}


def test_default_models_and_missing_backends(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "CHANGE_REPORT_API_KEY_FILE", "CHANGE_REPORT_ANALYSIS_MODEL"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings.from_env()
    assert (settings.analysis_model, settings.big_event_model) == ("claude-opus-5-5", "claude-fable-5-2")
    assert settings.model_fallbacks == ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"]
    assert (settings.joker_backend, settings.joker_max_per_day, settings.joker_max_per_week) == ("codex_cli", 2, 4)
    assert settings.api_monthly_cap_usd == 10.0
    settings.claude_bin = "definitely-not-installed-claude"
    assert build_claude(settings) is None


# -- telegram ----------------------------------------------------------------------
def test_split_message_keeps_lines_whole():
    text = "\n".join(f"line {index} " + "x" * 50 for index in range(200))
    chunks = split_message(text, limit=1000)
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert "\n".join(chunks) == text


def test_telegram_not_configured_does_not_send():
    post = RecordingPost()
    assert TelegramSender("", "", http_post=post).send(["hi"]) is False and post.payloads == []


def test_telegram_retries_then_gives_up_only_on_that_message():
    waits, answers = [], [500, 500, 200, 500, 500, 500]

    def post(url, json=None, timeout=None):
        status = answers.pop(0)
        return FakeResponse(payload={"ok": status == 200}, status_code=status)

    sender = TelegramSender("t", "42", http_post=post, sleep=waits.append)
    assert sender.send_pending(["first", "second", "third"]) == ["second", "third"]
    assert waits == [2.0, 6.0, 2.0, 6.0]


# -- failover ------------------------------------------------------------------------
class FlakyBackend:
    """Fails per model with a given kind; otherwise answers."""

    def __init__(self, backend, failures=None):
        self.backend, self.failures, self.calls = backend, failures or {}, []

    def complete_json(self, *, role, model, system, user, schema):
        self.calls.append(model)
        if model in self.failures:
            raise LLMError("nope", self.failures[model])
        return LLMResult(data={"ok": model}, model=model, backend=self.backend, usage={"input_tokens": 1_000_000})


ORDER = ["claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"]
PRICES = parse_prices("claude-fable-5-2=8/40,claude-opus-5-5=4/20,claude-sonnet-5-5=2/10")


def ask(chain, model="claude-fable-5-2"):
    return chain.complete_json(role="analyst", model=model, system="s", user="u", schema={})


def test_subscription_quota_falls_over_to_api_credit_for_the_same_model(tmp_path):
    cli = FlakyBackend("claude_cli", {"claude-fable-5-2": "quota"})
    api = FlakyBackend("anthropic_api")
    budget = ApiBudget(tmp_path / "api_spend.json", 10.0, PRICES, today=lambda: date(2026, 12, 8))
    chain = ClaudeChain(cli, api, ORDER, budget)
    result = ask(chain)
    assert (result.model, result.backend) == ("claude-fable-5-2", "anthropic_api")
    assert result.attempts == [{"model": "claude-fable-5-2", "backend": "claude_cli", "kind": "quota"}]
    assert result.cost_usd == 8.0 and budget.spent() == 8.0 and chain.api_calls == 1
    # Second call: the subscription is not asked again for the model whose quota is gone.
    ask(chain)
    assert cli.calls == ["claude-fable-5-2"] and budget.spent() == 16.0
    # The monthly cap is reached now: the API is not used, the next model on the subscription is.
    third = ask(chain)
    assert (third.model, third.backend) == ("claude-opus-5-5", "claude_cli")
    assert third.attempts[0]["backend"] == "anthropic_api_cap"
    assert "월 상한" in src_llm.describe_attempts(third.attempts, third.model, third.backend)
    # A new month starts with a fresh allowance.
    assert ApiBudget(tmp_path / "api_spend.json", 10.0, PRICES, today=lambda: date(2027, 1, 4)).allows()


def test_model_order_and_total_failure():
    cli = FlakyBackend("claude_cli", {"claude-fable-5-2": "timeout", "claude-opus-5-5": "other"})
    result = ask(ClaudeChain(cli, None, ORDER))
    assert result.model == "claude-sonnet-5-5" and [item["kind"] for item in result.attempts] == ["timeout", "other"]
    # Everyday analysis starts from Opus and never climbs up to Fable.
    assert ask(ClaudeChain(FlakyBackend("claude_cli", {"claude-opus-5-5": "quota"}), None, ORDER),
               "claude-opus-5-5").model == "claude-sonnet-5-5"
    # Expired login: the CLI is tried once, then only the API answers.
    cli = FlakyBackend("claude_cli", {name: "auth" for name in ORDER})
    api = FlakyBackend("anthropic_api", {"claude-fable-5-2": "quota"})
    chain = ClaudeChain(cli, api, ORDER)
    assert ask(chain).backend == "anthropic_api" and cli.calls == ["claude-fable-5-2"]
    with pytest.raises(LLMError) as caught:
        ask(ClaudeChain(FlakyBackend("claude_cli", {name: "quota" for name in ORDER}), None, ORDER))
    assert caught.value.kind == "quota" and caught.value.reason_ko == "한도 초과"


def test_api_key_can_be_read_from_another_tools_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER=1\nexport ANTHROPIC_HERMES_KEY='sk-test-value'\n", encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("CHANGE_REPORT_API_KEY_FILE", str(env_file))
    monkeypatch.setenv("CHANGE_REPORT_API_KEY_NAME", "ANTHROPIC_HERMES_KEY")
    assert Settings.from_env().anthropic_api_key == "sk-test-value"
    assert env_file.read_text(encoding="utf-8").startswith("OTHER=1")  # read-only
    monkeypatch.setenv("CHANGE_REPORT_API_KEY_FILE", str(tmp_path / "missing"))
    assert Settings.from_env().anthropic_api_key == ""


def test_codex_cli_backend_uses_chatgpt_login_and_reads_last_message(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"], prompt=kwargs["input"], timeout=kwargs["timeout"])
        path = argv[argv.index("--output-last-message") + 1]
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('설명 없이 답합니다.\n{"result": "지지"}')
        return FakeCompleted("", 0)

    schema = {"type": "object", "properties": {"result": {"type": "string", "enum": ["지지", "반박"]}},
              "required": ["result"]}
    llm = CodexCliLLM("codex", run=fake_run, timeout=77)
    result = llm.complete_json(role="joker", model="top-model", system="SYS", user="USER", schema=schema)
    assert result.data == {"result": "지지"} and result.backend == "codex_cli"
    assert "OPENAI_API_KEY" not in seen["env"] and seen["timeout"] == 77
    assert seen["argv"][-3:] == ["--model", "top-model", "-"] and "read-only" in seen["argv"]
    assert seen["prompt"].startswith("SYS") and '"enum"' in seen["prompt"]

    def bad_answer(argv, **kwargs):
        path = argv[argv.index("--output-last-message") + 1]
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"result": "몰라요"}')
        return FakeCompleted("", 0)

    with pytest.raises(LLMError):
        CodexCliLLM("codex", run=bad_answer).complete_json(role="j", model="", system="s", user="u", schema=schema)

    class Limited:
        stdout, stderr, returncode = "", "You've hit your usage limit", 1

    with pytest.raises(LLMError) as caught:
        CodexCliLLM("codex", run=lambda *a, **k: Limited()).complete_json(
            role="j", model="", system="s", user="u", schema=schema
        )
    assert caught.value.kind == "quota"


def test_hermes_backend_parses_openai_style_answer():
    seen = {}

    def post(url, json=None, headers=None, timeout=None):
        seen.update(url=url, json=json, headers=headers)
        body = {"model": "glm", "choices": [{"message": {"content": "```json\n{\"candidates\": []}\n```"}}]}
        return FakeResponse(payload=body)

    llm = HermesLLM("http://127.0.0.1:8642/v1/", "local-key", http_post=post)
    result = llm.complete_json(
        role="hermes_extract", model="hermes-agent", system="s", user="u", schema=prompts.HERMES_EXTRACT_SCHEMA
    )
    assert result.data == {"candidates": []} and result.model == "glm"
    assert seen["url"] == "http://127.0.0.1:8642/v1/chat/completions"
    assert seen["headers"] == {"Authorization": "Bearer local-key"}
    with pytest.raises(LLMError) as caught:
        HermesLLM("http://x", http_post=lambda *a, **k: FakeResponse(status_code=429)).complete_json(
            role="r", model="m", system="s", user="u", schema={}
        )
    assert caught.value.kind == "quota"


def test_all_claude_paths_failing_still_sends_facts_and_reanalyzes_next_day(tmp_path):
    post = RecordingPost()
    outcome = run_once(tmp_path, post, llm=ScriptedLLM({"analyst": LLMError("limit", "quota")}))
    assert outcome.status == "sent"
    assert "AI 분석 미실행(한도 초과)" in post.payloads[1]["text"] and "+10.00%[E4]" in post.payloads[1]["text"]
    assert "삼성전자: <b>보류</b> · AI 분석 미실행" in post.payloads[0]["text"]
    record = next(Store(tmp_path).iter_records())
    assert record["scoring"]["scored"] is False and record["analysis"]["method"] == "failed"
    # Next day is quiet on its own, but the skipped analysis is made up.
    llm = ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())})
    next_day = run_once(
        tmp_path, post, now=datetime(2026, 12, 9, 18, 0, tzinfo=KST), llm=llm, spec=fake_spec(change_pct=1.0)
    )
    assert "AI 분석 미실행 뒤 재분석" in next_day.analyses[0].triggers and len(llm.calls) == 1


# -- quiet days, data gaps, carried verdicts ------------------------------------------
def test_quiet_day_carries_the_verdict_without_calling_ai(tmp_path):
    post = RecordingPost()
    spec = fake_spec(change_pct=1.0)
    first = run_once(tmp_path, post, spec=spec, llm=ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())}))
    assert first.analyses[0].triggers == ["유효한 판정 없음"] and not first.analyses[0].big_event
    quiet_llm = ScriptedLLM({})
    second = run_once(tmp_path, post, now=datetime(2026, 12, 9, 18, 0, tzinfo=KST), spec=spec, llm=quiet_llm)
    analysis = second.analyses[0]
    assert quiet_llm.calls == [] and analysis.carried_over and analysis.verdict == "중립" and not analysis.flipped
    assert "신규 판정 없음 · 마지막 분석 2026-12-08 · 만료 2027-01-08" in second.messages[0]
    verdicts = [record for record in Store(tmp_path).iter_records() if record["type"] == "verdict"]
    assert verdicts[0]["issue"]["carried_over"] is False and verdicts[0]["scoring"]["new_sample"] is True
    assert verdicts[0]["scoring"]["scored"] is True  # neutral is scored
    assert verdicts[0]["scoring"]["start_session"] == "2026-12-09"
    assert verdicts[0]["prompt_version"] == "2026-12-12-judge"  # a new prompt is scored apart from older verdicts
    assert verdicts[0]["sent_verdict"]["probability_20d"] == 0.5 and verdicts[0]["claude_draft"]["outlook_20d"] == "비슷함"
    carried = verdicts[1]
    assert carried["issue"]["issue_id"] == verdicts[0]["issue"]["issue_id"] and carried["issue"]["carried_over"] is True
    assert carried["scoring"]["new_sample"] is False and carried["weights"]["joker"] == 0
    # After the expiry date the stock is analyzed again even on a quiet day.
    late_llm = ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())})
    third = run_once(tmp_path, post, now=datetime(2027, 1, 11, 18, 0, tzinfo=KST), spec=spec, llm=late_llm, force=True)
    assert third.analyses[0].triggers == ["이전 판정 만료"] and len(late_llm.calls) == 1


def gap_spec(price_status=DataStatus.OK, disclosure_status=DataStatus.NO_EVENT, change_pct=1.0):
    def disclosure(topic, security, ctx):
        return FetchResult(topic=topic.value, status=disclosure_status, provider="fake")

    spec = fake_spec(change_pct=change_pct)
    spec.providers = [
        StaticProvider(
            "fake",
            {
                Topic.PRICE: price_answer(change_pct, price_status),
                Topic.INDEX: price_answer(1.0),
                Topic.DISCLOSURE: disclosure,
                Topic.MARKET_ALERT: no_event,
            },
        )
    ]
    return spec


def test_failed_collection_is_a_data_gap_not_a_quiet_day(tmp_path):
    post = RecordingPost()
    llm = ScriptedLLM({})
    outcome = run_once(tmp_path, post, spec=gap_spec(price_status=DataStatus.FETCH_FAILED), llm=llm)
    analysis = outcome.analyses[0]
    assert llm.calls == [] and (analysis.day_level, analysis.verdict, analysis.missing) == ("gap", "보류", ["시세"])
    assert "삼성전자: <b>보류</b> · 자료 누락(시세)" in outcome.messages[0]
    assert "조용한 날로 보지 않음" in outcome.messages[1]
    record = next(Store(tmp_path).iter_records())
    assert record["scoring"]["scored"] is False  # a hold is never scored
    # A valid verdict plus a failed disclosure lookup: carried, but flagged as a gap, and re-checked next day.
    tmp2 = tmp_path / "second"
    run_once(tmp2, post, spec=gap_spec(), llm=ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())}))
    flagged = run_once(
        tmp2, post, now=datetime(2026, 12, 9, 18, 0, tzinfo=KST), llm=ScriptedLLM({}),
        spec=gap_spec(disclosure_status=DataStatus.FETCH_FAILED),
    )
    assert flagged.analyses[0].day_level == "gap" and flagged.analyses[0].carried_over
    assert "자료 누락(공시) · 이전 판정 유지" in flagged.messages[0]
    recheck = ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())})
    after = run_once(tmp2, post, now=datetime(2026, 12, 10, 18, 0, tzinfo=KST), llm=recheck, spec=gap_spec())
    assert after.analyses[0].triggers == ["자료 누락 뒤 재확인"] and len(recheck.calls) == 1


def test_big_event_day_uses_the_higher_model():
    settings = Settings()
    for change, model in ((10.0, settings.big_event_model), (4.0, settings.analysis_model)):
        spec = fake_spec(change_pct=change)
        deck = collect(spec, make_ctx())
        llm = ScriptedLLM({"analyst": analyst_answer()})
        day = triage(settings, deck, spec.securities[0], TRADE_DATE)
        StockAnalyzer(spec, settings, llm, UsageLedger()).analyze(spec.securities[0], deck, TRADE_DATE, "", day)
        assert day.level == "active" and llm.calls[0]["model"] == model


def test_provider_fallback_is_recorded_and_shown(tmp_path):
    spec = fake_spec()
    primary = StaticProvider("primary", {Topic.PRICE: price_answer(status=DataStatus.FETCH_FAILED)}, group="px")
    backup = StaticProvider("backup", {Topic.PRICE: price_answer(10.0)}, group="px")
    spec.providers = [primary, backup] + [
        StaticProvider("rest", {Topic.INDEX: price_answer(1.0), Topic.DISCLOSURE: no_event, Topic.MARKET_ALERT: no_event})
    ]
    outcome = run_once(tmp_path, RecordingPost(), spec=spec)
    assert primary.calls and backup.calls and "로 대체 수집)" in outcome.messages[1]
    # (the canned answers all report themselves as provider "fake")
    assert next(Store(tmp_path).iter_records())["data_status"]["price"]["fallback_from"] == "fake"


def test_kr_stocks_use_the_regular_session_like_the_index():
    # Measured 2026-12-11: combined (KRX+NXT) closes made Samsung look 1.5%p better than KOSPI when on the
    # regular session it was 0.53%p worse. Stocks and the index must share the 15:30 KRX close.
    from src.change_report.markets import build_market
    from src.change_report.providers.kr_price import RegularSessionPriceProvider, YfinancePriceProvider

    spec = build_market("KR", Settings())
    assert [p.name for p in spec.providers_for(Topic.PRICE)] == ["KRX 정규장 시세"]
    assert [p.name for p in spec.providers_for(Topic.INDEX)] == ["FinanceDataReader", "yfinance"]
    assert not YfinancePriceProvider(reader=lambda *a: price_frame()).supports(Topic.PRICE)
    assert "정규장" in spec.session_label and "NXT" not in spec.session_label
    ctx = make_ctx()
    cards = {c.metric: c for c in RegularSessionPriceProvider(reader=lambda *a: price_frame()).fetch(Topic.PRICE, SAMSUNG, ctx).cards}
    assert "정규장" in cards["close"].label and cards["close"].published_at.endswith("15:30 KST")
    assert "KRX+NXT" in cards["volume"].label
    index = {c.metric: c for c in FdrPriceProvider(reader=lambda *a: price_frame()).fetch(Topic.INDEX, None, ctx).cards}
    assert index["close"].label == "코스피 정규장 종가" and index["close"].published_at.endswith("15:30 KST")
    assert spec.combined_close_time == "20:00"


def test_regular_session_frame_takes_the_1530_bar_and_the_combined_volume():
    from src.change_report.providers.kr_price import regular_session_frame

    days = pd.to_datetime(["2026-12-09", "2026-12-10", "2026-12-11"])
    history = pd.DataFrame({"Open": [182800.0, 190000.0, 178300.0], "High": [184200.0, 191700.0, 179900.0],
                            "Low": [181200.0, 184100.0, 175900.0], "Close": [182400.0, 186900.0, float("nan")],
                            "Volume": [1.0, 2.0, 3.0]}, index=days)
    combined = pd.DataFrame({"Open": [182800.0, 190000.0, 182000.0], "High": [1.0] * 3, "Low": [1.0] * 3,
                             "Close": [182400.0, 186700.0, 179500.0], "Volume": [11748076.0, 25155133.0, 23603364.0]},
                            index=days)
    bars = {"2026-12-11": [{"localDateTime": "20261211090000", "openPrice": 178300.0, "highPrice": 179000.0,
                            "lowPrice": 178100.0, "currentPrice": 178200.0},
                           {"localDateTime": "20261211153000", "openPrice": 175900.0, "highPrice": 175900.0,
                            "lowPrice": 175900.0, "currentPrice": 175900.0}]}
    frame = regular_session_frame("005930", "2026-12-01", "2026-12-11", history=lambda *a: history,
                                  combined=lambda *a: combined, minute=lambda code, day: bars.get(day, []))
    # yfinance had no close yet: the 15:30 closing-auction bar fills it; the combined 179,500 is never used.
    assert list(frame["Close"]) == [182400.0, 186900.0, 175900.0]
    assert frame["Volume"].iloc[-1] == 23603364.0
    # A session yfinance has not listed at all is built from the bars; none at all leaves it out.
    frame = regular_session_frame("005930", "2026-12-01", "2026-12-11", history=lambda *a: history.iloc[:2],
                                  combined=lambda *a: combined, minute=lambda code, day: bars.get(day, []))
    assert frame.loc["2026-12-11", "Open"] == 178300.0 and frame.loc["2026-12-11", "Close"] == 175900.0
    frame = regular_session_frame("005930", "2026-12-01", "2026-12-11", history=lambda *a: history.iloc[:2],
                                  combined=lambda *a: combined, minute=lambda code, day: [])
    assert pd.Timestamp("2026-12-11") not in frame.index


def test_run_before_the_nxt_close_is_flagged(tmp_path):
    early_spec, late_spec = fake_spec(), fake_spec()
    early_spec.combined_close_time = late_spec.combined_close_time = "20:00"
    early = run_once(tmp_path / "early", RecordingPost(), spec=early_spec, dry_run=True)
    late = run_once(tmp_path / "late", RecordingPost(), spec=late_spec, dry_run=True,
                    now=datetime(2026, 12, 8, 20, 5, tzinfo=KST))
    assert any("넥스트레이드 마감(20:00) 전에 실행" in note for note in early.notes)
    assert not any("넥스트레이드" in note for note in late.notes)


# -- joker ----------------------------------------------------------------------------
ORIGINAL = "제 1 조 (목적) 본 계약의 공급 금액은 1,234,567 백만원 이며 계약 기간은 내년 말까지 이다. 발행 주식 수 50,000 주."


class FilingProvider(StaticProvider):
    def original_text(self, card):
        return self._original


def filing_spec(original=ORIGINAL):
    def filing(topic, security, ctx):
        card = EvidenceCard(
            security=security.key, topic=topic.value, metric="disclosure:20261208000001", label="삼성전자 공시(공급계약)",
            unit="EVENT", kind="event", text="단일판매ㆍ공급계약체결", as_of=ctx.trade_date.isoformat(), source="filings",
            doc_id="20261208000001", important=True, published_at=ctx.trade_date.isoformat(),
            published_precision="date",
        )
        return FetchResult(topic=topic.value, status=DataStatus.OK, provider="filings", cards=[card])

    spec = fake_spec(change_pct=1.0)
    provider = FilingProvider(
        "filings",
        {
            Topic.PRICE: price_answer(1.0), Topic.INDEX: price_answer(1.0),
            Topic.DISCLOSURE: filing, Topic.MARKET_ALERT: no_event,
        },
    )
    provider._original = original
    spec.providers = [provider]
    return spec


def strong_answer():
    return analyst_answer(
        key_cards=("E5",), confidence="높음", changes=[stmt("새 공급계약 공시 {E5}가 나왔다.", E5="none")]
    )


def joker_answer(result, quote="공급 금액은 1,234,567 백만원"):
    return {"result": result, "card_id": "E5", "source_location": "제1조", "quote": quote, "affected_claim": "1"}


def joker_run(tmp_path, joker_llm, post=None, **overrides):
    settings = Settings(
        data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", hermes_enabled=False, **overrides
    )
    settings.codex_bin = "definitely-not-installed-codex"
    # This week's blind audit is already done, so these runs only exercise the event check.
    JokerBudget(tmp_path / "joker_budget.json", 2, 4).record("audit", PREV_DATE, "KR:005930", ok=True)
    return run_once(
        tmp_path, post or RecordingPost(), settings=settings, spec=filing_spec(),
        llm=ScriptedLLM({"analyst": strong_answer()}), joker_llm=joker_llm,
    )


def test_joker_agreement_never_raises_confidence(tmp_path):
    joker = ScriptedLLM({"joker_verify": joker_answer("지지")})
    outcome = joker_run(tmp_path, joker)
    analysis = outcome.analyses[0]
    assert (analysis.verdict, analysis.confidence, analysis.outlook_20d) == ("상승", "높음", "높음")
    assert analysis.joker["result"] == "지지" and analysis.joker["trigger"] == "강한 결론이 독립 출처 한 곳에 의존"
    assert "이의 없음(확신도는 올리지 않음)" in outcome.messages[1]
    # The joker sees the claim and the original, not the verdict.
    prompt = joker.calls[0]["user"]
    assert "1,234,567 백만원" in prompt and "새 공급계약 공시" in prompt and "상승" not in prompt
    record = next(Store(tmp_path).iter_records())
    assert record["joker_opinion"]["quote_verified"] is True and record["claude_draft"]["verdict"] == "상승"
    assert record["sent_verdict"]["verdict"] == "상승" and record["sent_verdict"]["probability_20d"] == 0.65


def test_verified_refutation_drops_the_card_and_rules_run_again(tmp_path):
    outcome = joker_run(tmp_path, ScriptedLLM({"joker_verify": joker_answer("반박")}))
    analysis = outcome.analyses[0]
    assert (analysis.verdict, analysis.key_cards, analysis.changes) == ("보류", [], [])
    assert any("E5 카드를 빼고 같은 규칙으로 다시 계산" in note for note in analysis.adjustments)
    assert any("핵심 근거" in note for note in analysis.adjustments) and analysis.joker["excluded_card"] == "E5"
    record = next(Store(tmp_path).iter_records())
    assert (record["claude_draft"]["verdict"], record["sent_verdict"]["verdict"]) == ("상승", "보류")


def test_unverified_refutation_only_marks_a_split(tmp_path):
    joker = ScriptedLLM({"joker_verify": joker_answer("반박", quote="원문에 없는 지어낸 구절입니다")})
    analysis = joker_run(tmp_path, joker).analyses[0]
    assert (analysis.verdict, analysis.confidence, analysis.opinion_split) == ("상승", "높음", True)
    assert any("의견 갈림" in note for note in analysis.adjustments)


def test_joker_failure_or_missing_joker_still_sends(tmp_path):
    post = RecordingPost()
    outcome = joker_run(tmp_path, ScriptedLLM({"joker_verify": LLMError("limit", "quota")}), post)
    assert outcome.status == "sent" and outcome.analyses[0].verdict == "상승"
    assert outcome.analyses[0].joker == {
        "status": "not_run", "trigger": "강한 결론이 독립 출처 한 곳에 의존", "card_id": "E5", "sample_source": "event",
        "reason": "한도 초과",
    }
    assert "조커 미실행(한도 초과)" in post.payloads[1]["text"] and "이의 없음" not in post.payloads[1]["text"]
    budget = JokerBudget(tmp_path / "joker_budget.json", 2, 4)
    assert budget.used(TRADE_DATE, "event") == (1, 1)  # a failed call still counts
    missing = joker_run(tmp_path / "none", None)
    assert missing.status == "sent" and missing.analyses[0].joker["reason"] == "조커 실행 파일 없음"


def test_joker_budget_per_day_and_week(tmp_path):
    budget = JokerBudget(tmp_path / "joker_budget.json", 2, 4)
    monday, tuesday, friday = date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 11)
    assert budget.refusal("event", monday) == ""
    budget.record("event", monday, "KR:005930", ok=True)
    budget.record("event", monday, "KR:000660", ok=False)
    assert budget.refusal("event", monday) == "하루 상한 도달"
    # Two weekly slots stay reserved for the blind audit and the common-risk check.
    assert "주간 상한" in budget.refusal("event", tuesday)
    assert budget.refusal("audit", tuesday) == "" and budget.refusal("common_risk", friday) == ""
    budget.record("audit", tuesday, "KR:005930", ok=True)
    assert budget.refusal("audit", friday) == "이번 주에 이미 실행"
    budget.record("common_risk", friday, "KR:MARKET", ok=True)
    assert budget.refusal("event", friday) == "주간 상한 도달"
    assert budget.refusal("event", date(2026, 12, 14)) == ""  # new week
    # Budget exhausted: the report says the joker did not run.
    spent = JokerBudget(tmp_path / "run" / "joker_budget.json", 2, 4)
    spent.record("event", TRADE_DATE, "x", ok=True)
    spent.record("event", TRADE_DATE, "y", ok=True)
    joker = ScriptedLLM({"joker_verify": joker_answer("지지")})
    outcome = joker_run(tmp_path / "run", joker)
    assert joker.calls == [] and outcome.analyses[0].joker["reason"] == "하루 상한 도달"
    assert outcome.status == "sent"


def test_weekly_blind_audit_and_common_risk_are_recorded_not_applied(tmp_path):
    joker = ScriptedLLM(
        {
            "joker_audit": {"outlook_5d": "낮음", "outlook_20d": "낮음", "key_cards": ["E4"]},
            "joker_common_risk": {
                "common_risk": "있음", "shared_cards": ["E2"],
                "summary": [stmt("지수 움직임 {E2}에 함께 기대고 있습니다.", E2="up"), stmt("숫자 100을 직접 씀", E2="none")],
            },
        }
    )
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", hermes_enabled=False)
    outcome = run_once(
        tmp_path, RecordingPost(), settings=settings, joker_llm=joker,
        now=datetime(2026, 12, 11, 18, 0, tzinfo=KST),  # Friday: last session of the week
    )
    assert outcome.analyses[0].verdict == "상승"  # the audit's opposite view changes nothing
    audit_prompt = next(call["user"] for call in joker.calls if call["role"] == "joker_audit")
    assert "상승" not in audit_prompt and "방송" not in audit_prompt
    assert "주간 공통 위험 점검(조커)</b>: 있음" in outcome.messages[0]
    assert "+1.00%[E2]에 함께 기대고" in outcome.messages[0] and "숫자 100" not in outcome.messages[0]
    records = {record["type"]: record for record in Store(tmp_path).iter_records()}
    assert records["blind_audit"]["sample_source"] == "random" and records["blind_audit"]["outlook_20d"] == "낮음"
    assert records["common_risk"]["common_risk"] == "있음"


# -- hermes -----------------------------------------------------------------------------
def test_hermes_candidates_become_cards_only_after_matching_the_original(tmp_path):
    good = {"label": "공급 금액", "value_text": "1,234,567", "unit": "백만원", "quote": "공급 금액은 1,234,567 백만원"}
    assert verify_candidate(good, ORIGINAL) == 1_234_567_000_000.0
    for change in (
        {"value_text": "9,999,999"},  # digits not in the quote
        {"quote": "공급 금액은 1,234,567 억원 이라고 한다"},  # quote not in the original
        {"unit": "억원"},  # unit not in the quote or the table header
        {"label": "금액 1,234"},  # the label must not carry numbers
    ):
        assert verify_candidate({**good, **change}, ORIGINAL) is None

    hermes = ScriptedLLM(
        {
            "hermes_extract": {"candidates": [good, {**good, "value_text": "7"}]},
            "hermes_shadow": {"outlook_5d": "낮음", "outlook_20d": "매우 낮음", "key_cards": []},
        }
    )
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=True, hermes_model="hermes-agent")
    llm = ScriptedLLM({"analyst": analyst_answer(key_cards=("E6",), changes=[stmt("공급 금액은 {E6}이다.", E6="none")])})
    outcome = run_once(tmp_path, RecordingPost(), settings=settings, spec=filing_spec(), llm=llm, hermes_llm=hermes)
    assert "E6 | 삼성전자 공시 본문 · 공급 금액 | 1,234,567,000,000원" in llm.calls[0]["user"]
    assert "허비서 추출" in llm.calls[0]["user"] and "E7" not in llm.calls[0]["user"]
    assert "공급 금액은 1,234,567,000,000원[E6]이다." in outcome.messages[1]
    record = next(Store(tmp_path).iter_records())
    # The shadow verdict is recorded with weight zero and never reaches Claude or the verdict.
    assert record["baselines"]["glm_shadow"] == {
        "status": "done", "weight": 0, "model": "hermes-agent", "outlook_5d": "낮음", "outlook_20d": "매우 낮음",
    }
    assert record["sent_verdict"]["verdict"] == "상승" and "매우 낮음" not in llm.calls[0]["user"]


def test_hermes_down_is_noted_and_report_still_goes_out(tmp_path):
    hermes = ScriptedLLM({"hermes_shadow": LLMError("refused", "unavailable")})
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=True, hermes_model="hermes-agent")
    outcome = run_once(tmp_path, RecordingPost(), settings=settings, hermes_llm=hermes)
    assert outcome.status == "sent" and "허비서 연결 실패(접속 주소 응답 없음)" in outcome.messages[0]
    assert next(Store(tmp_path).iter_records())["baselines"]["glm_shadow"]["status"] == "not_run"


def test_helper_model_is_off_by_default_and_never_falls_back_to_the_shared_agent(tmp_path, monkeypatch):
    from src.change_report.llm import build_hermes, hermes_block_reason
    from src.change_report.settings import is_shared_agent_url

    for name in ("HERMES_ENABLED", "HERMES_BASE_URL", "HERMES_MODEL", "HERMES_API_KEY", "HERMES_ALLOW_SHARED_AGENT"):
        monkeypatch.delenv(name, raising=False)
    default = Settings.from_env()
    assert default.hermes_enabled is False and default.hermes_base_url == "" and build_hermes(default) is None

    assert is_shared_agent_url("http://127.0.0.1:8642/v1") and is_shared_agent_url("http://localhost:8642/p/x/v1")
    assert not is_shared_agent_url("https://api.example.com/v4") and not is_shared_agent_url("http://127.0.0.1:9000/v1")

    shared = Settings(data_dir=tmp_path, hermes_enabled=True, hermes_base_url="http://127.0.0.1:8642/v1", hermes_model="m")
    assert build_hermes(shared) is None and "8642" in hermes_block_reason(shared)
    half = Settings(data_dir=tmp_path, hermes_enabled=True, hermes_base_url="https://api.example.com/v4")
    assert build_hermes(half) is None and "미설정" in hermes_block_reason(half)
    direct = Settings(data_dir=tmp_path, hermes_enabled=True, hermes_base_url="https://api.example.com/v4", hermes_model="m")
    assert build_hermes(direct) is not None and hermes_block_reason(direct) == ""

    # A blocked helper is reported in the operations notes; the report still goes out.
    blocked = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                       hermes_enabled=True, hermes_base_url="http://127.0.0.1:8642/v1", hermes_model="hermes-agent")
    blocked.codex_bin = "definitely-not-installed-codex"
    outcome = run_once(tmp_path, RecordingPost(), settings=blocked, llm=ScriptedLLM({"analyst": analyst_answer()}))
    assert outcome.status == "sent" and "허비서 공용 통로(8642)" in outcome.messages[0]


def test_helper_key_can_be_read_from_another_env_file(tmp_path, monkeypatch):
    env_file = tmp_path / "other.env"
    env_file.write_text("GLM_API_KEY=glm-test-value\n", encoding="utf-8")
    monkeypatch.delenv("HERMES_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_API_KEY_FILE", str(env_file))
    monkeypatch.setenv("HERMES_API_KEY_NAME", "GLM_API_KEY")
    assert Settings.from_env().hermes_api_key == "glm-test-value"


def test_momentum_baseline_is_a_rule_only_verdict():
    assert momentum_baseline(5.0, 1.0)["verdict"] == "상승" and momentum_baseline(-2.0, 1.0)["verdict"] == "하락"
    assert momentum_baseline(None, 1.0)["status"] == "not_run"


# -- scoring windows ---------------------------------------------------------------------
def ohlc(closes, end="2026-12-08", opens=None):
    days = pd.bdate_range(end=end, periods=len(closes))
    opens = opens or closes
    return pd.DataFrame(
        {"Open": opens, "High": [value + 1.5 for value in closes], "Low": [value - 1.5 for value in closes],
         "Close": closes},
        index=days,
    )


def test_scoring_uses_one_window_function_for_stock_and_index():
    assert (SCORING_VERSION, SCORING_EVENT) == (3, "stock price return > KOSPI price index return (KRX regular session)")
    start = date(2026, 12, 9)
    days = pd.bdate_range(start="2026-12-09", periods=20)
    stock = pd.DataFrame({"Open": [100.0] * 20, "Close": [100.0] * 4 + [110.0] + [100.0] * 14 + [120.0]}, index=days)
    index = pd.DataFrame({"Open": [50.0] * 20, "Close": [50.0] * 4 + [51.0] + [50.0] * 14 + [65.0]}, index=days)
    # Open of the first session after delivery -> close of the 5th / 20th session, for both series.
    assert window_return(stock, start, 5) == pytest.approx(10.0) and window_return(index, start, 5) == pytest.approx(2.0)
    five = score_window(stock, index, start, 5, ex_dividend_dates=[date(2026, 12, 29)])
    assert (five["status"], five["end_session"], five["beat_index"]) == ("scored", "2026-12-15", True)
    assert five["excess_pct_point"] == pytest.approx(8.0) and five["ex_dividend_in_window"] is False
    twenty = score_window(stock, index, start, 20, ex_dividend_dates=[date(2026, 12, 29)])
    assert twenty["beat_index"] is False and twenty["ex_dividend_in_window"] is True
    # Not enough sessions yet, a missing start session, or windows that do not line up: no score.
    assert score_window(stock.iloc[:4], index, start, 5)["status"] == "missing"
    assert window_return(stock.iloc[1:], start, 5) is None
    assert score_window(stock.drop(days[2]), index, start, 5)["status"] == "missing"


# -- shadow rules --------------------------------------------------------------------------
CHOPPY = [100.0 + (1 if index % 2 else -1) for index in range(57)]


def test_shadow_rules_states_and_missing_data():
    policy = shadow_rules.load_policy()
    entered = shadow_rules.evaluate(ohlc(CHOPPY + [99.0, 99.0, 94.0]), TRADE_DATE, policy)["rsi_reversal_5d"]
    assert entered["state"] == "fired" and entered["values"]["rsi"] < 30 and entered["values"]["adx"] < 20
    assert (entered["primary_horizon"], entered["secondary_horizon"]) == (5, 20)
    assert entered["rule_version"].startswith("rsi_reversal_5d/v1/attempt1:") and "rsi_below=30" in entered["rule_version"]
    # Already inside the zone yesterday: not a first entry.
    stayed = shadow_rules.evaluate(ohlc(CHOPPY + [99.0, 94.0, 93.0]), TRADE_DATE, policy)["rsi_reversal_5d"]
    assert stayed["state"] == "not_fired"

    breakout = shadow_rules.evaluate(ohlc(CHOPPY + [101.0, 101.0, 104.0]), TRADE_DATE, policy)
    assert breakout["donchian_breakout_20d"]["state"] == "fired"
    assert breakout["donchian_breakout_20d"]["values"]["prior_high"] == 102.5  # today's own high is not in the channel
    # A second new high in a row belongs to the same event.
    second = shadow_rules.evaluate(ohlc(CHOPPY + [101.0, 104.0, 107.0]), TRADE_DATE, policy)
    assert second["donchian_breakout_20d"]["state"] == "not_fired"

    # Gaps are never filled in: an empty or zero price anywhere in the window means "missing".
    frame = ohlc(CHOPPY + [101.0, 101.0, 104.0])
    for column, value in (("High", float("nan")), ("Open", 0.0)):
        broken = frame.copy()
        broken.iloc[30, broken.columns.get_loc(column)] = value
        assert {r["state"] for r in shadow_rules.evaluate(broken, TRADE_DATE, policy).values()} == {"missing"}
    for bad in (None, frame.iloc[:-1], frame.iloc[10:], frame.drop(columns=["Low"])):
        assert {r["state"] for r in shadow_rules.evaluate(bad, TRADE_DATE, policy).values()} == {"missing"}


def test_virtual_merlin_copies_the_real_verdict_unless_the_rule_fired():
    policy = shadow_rules.load_policy()
    neutral = {"verdict": "중립", "confidence": "보통", "outlook_5d": "비슷함", "outlook_20d": "비슷함"}
    quiet = shadow_rules.evaluate(ohlc(CHOPPY + [99.0, 101.0, 99.0]), TRADE_DATE, policy)
    copies = shadow_rules.virtual_policies(neutral, quiet, policy)
    actual = {"verdict": "중립", "outlook_5d": "비슷함", "outlook_20d": "비슷함"}
    assert copies["actual_merlin"] == actual
    for name in shadow_rules.RULE_NAMES:
        copy = copies[f"merlin_plus_{name}"]
        assert {key: copy[key] for key in actual} == actual and copy["policy_diverged"] is False
    fired = shadow_rules.evaluate(ohlc(CHOPPY + [101.0, 101.0, 104.0]), TRADE_DATE, policy)
    diverged = shadow_rules.virtual_policies(neutral, fired, policy)["merlin_plus_donchian_breakout_20d"]
    assert (diverged["verdict"], diverged["outlook_20d"], diverged["policy_diverged"]) == ("상승", "높음", True)
    # The candidate never overrides a verdict that already has a direction, or a hold.
    down = {"verdict": "하락", "outlook_5d": "낮음", "outlook_20d": "낮음"}
    assert shadow_rules.virtual_policies(down, fired, policy)["merlin_plus_donchian_breakout_20d"]["policy_diverged"] is False


def test_shadow_results_stay_out_of_prompts_and_telegram(tmp_path):
    def price_with_rows(topic, security, ctx):
        result = price_answer(4.0)(topic, security, ctx)
        ctx.state.setdefault("_frames", {})[security.key] = ohlc(CHOPPY + [101.0, 101.0, 104.0])
        return result

    spec = filing_spec()
    spec.providers[0]._answers[Topic.PRICE] = price_with_rows
    llm = ScriptedLLM({"analyst": analyst_answer("중립", key_cards=())})
    joker = ScriptedLLM({"joker_audit": {"outlook_5d": "비슷함", "outlook_20d": "비슷함", "key_cards": []}})
    hermes = ScriptedLLM(
        {"hermes_extract": {"candidates": []}, "hermes_shadow": {"outlook_5d": "비슷함", "outlook_20d": "비슷함", "key_cards": []}}
    )
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42",
                        hermes_enabled=True, hermes_model="hermes-agent")
    post = RecordingPost()
    outcome = run_once(tmp_path, post, settings=settings, spec=spec, llm=llm, joker_llm=joker, hermes_llm=hermes)
    record = next(Store(tmp_path).iter_records())
    assert record["shadow_rules"]["donchian_breakout_20d"]["state"] == "fired"
    assert record["policies"]["merlin_plus_donchian_breakout_20d"]["policy_diverged"] is True
    assert record["policies"]["actual_merlin"]["verdict"] == record["sent_verdict"]["verdict"] == "중립"
    assert record["weights"]["donchian_breakout_20d"] == 0 and record["weights"]["rsi_reversal_5d"] == 0
    assert record["scoring"]["scoring_version"] == 3 and "regular session" in record["scoring"]["event"]
    assert outcome.analyses[0].verdict == "중립" and outcome.analyses[0].triggers == [
        "새 공시·경보", "큰 가격 움직임", "유효한 판정 없음",  # the breakout itself is not a trigger
    ]
    seen = [call["user"] for client in (llm, joker, hermes) for call in client.calls]
    seen += [payload["text"] for payload in post.payloads]
    assert llm.calls and joker.calls and hermes.calls
    for text in seen:
        lowered = text.lower()
        assert not any(word in lowered for word in ("rsi", "adx", "donchian", "돈치안", "그림자", "shadow", "merlin_plus"))
    # The raw rows are scratch data and never reach the saved state.
    assert "_frames" not in json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))


# -- explanation cards -----------------------------------------------------------------------
def test_correction_filing_is_linked_and_its_before_after_part_becomes_a_card():
    original = "정정신고(보고) 1. 정정대상 공시서류 2. 정정사유 : 금액 변경 3. 정정사항 항목 계약금액 정정전 1,000 정정후 1,500"

    def filings(topic, security, ctx):
        common = dict(
            security=security.key, topic=topic.value, unit="EVENT", kind="event", as_of=ctx.trade_date.isoformat(),
            source="filings", published_at=ctx.trade_date.isoformat(), published_precision="date", important=True,
        )
        first = EvidenceCard(metric="disclosure:1", label="삼성전자 공시(공급계약)", text="공급계약체결", doc_id="1", **common)
        fix = EvidenceCard(
            metric="disclosure:2", label="삼성전자 공시(공급계약) 정정", text="[기재정정]공급계약체결", doc_id="2",
            revision_of="1", **common,
        )
        return FetchResult(topic=topic.value, status=DataStatus.OK, provider="filings", cards=[first, fix])

    spec = filing_spec(original)
    spec.providers[0]._answers[Topic.DISCLOSURE] = filings
    deck = collect(spec, make_ctx())
    add_correction_cards(spec, deck)
    extra = [card for card in deck.for_owner("KR:005930") if card.metric.startswith("correction:")]
    assert len(extra) == 1 and (extra[0].doc_id, extra[0].revision_of) == ("2", "1")
    assert extra[0].text.startswith("정정사항 항목 계약금액 정정전 1,000 정정후 1,500")
    assert "정정(원 공시 1)" in build_user_prompt(spec, deck, spec.securities[0], TRADE_DATE)


def test_periodic_report_makes_same_basis_financial_cards_then_background(tmp_path):
    rows = [
        {"sj_div": "CIS", "account_id": "ifrs-full_Revenue", "account_nm": "매출액", "thstrm_amount": "300",
         "thstrm_add_amount": "900", "frmtrm_q_amount": "250", "frmtrm_add_amount": "600"},
        # Only the quarter pair is complete here: it must not be mixed with a cumulative figure.
        {"sj_div": "CIS", "account_id": "dart_OperatingIncomeLoss", "account_nm": "영업이익", "thstrm_amount": "30",
         "thstrm_add_amount": "", "frmtrm_q_amount": "20", "frmtrm_add_amount": "55"},
        {"sj_div": "CF", "account_id": "ifrs-full_CashFlowsFromUsedInOperatingActivities",
         "account_nm": "영업활동현금흐름", "thstrm_amount": "-", "frmtrm_q_amount": "40"},
    ]
    calls = []

    def http_get(url, params=None, timeout=None):
        calls.append((url.rsplit("/", 1)[-1], params.get("reprt_code"), params.get("fs_div")))
        return FakeResponse(payload={"status": "000", "list": rows})

    provider = DartProvider("key", http_get=http_get)
    report = EvidenceCard(
        security="KR:005930", topic="disclosure", metric="disclosure:9", label="삼성전자 공시(정기보고서)", unit="EVENT",
        kind="event", text="분기보고서 (2026.09)", as_of="2026-12-08", source="OpenDART", doc_id="9", category="정기보고서",
    )
    state = {"dart_corp_codes": {"005930": "00126380"}}
    cards = {card.metric: card for card in provider.financial_cards(SAMSUNG, report, state)}
    assert calls == [("fnlttSinglAcntAll.json", "11014", "CFS")]
    assert cards["fin:revenue"].value == 900.0 and cards["fin:revenue_prior"].value == 600.0
    assert cards["fin:revenue"].label == "삼성전자 매출액(연결·누적)" and cards["fin:revenue_yoy"].value == pytest.approx(50.0)
    assert cards["fin:operating_income"].label == "삼성전자 영업이익(연결·분기)" and cards["fin:operating_income"].value == 30.0
    assert not any(metric.startswith("fin:operating_cash_flow") for metric in cards)  # incomplete pair: no card

    # Day one the cards are new; from the next day they come back as background and trigger nothing.
    class Reports(StaticProvider):
        def financial_cards(self, security, parent, run_state):
            return provider.financial_cards(SAMSUNG, parent, state)

    def run_day(day_state, with_report):
        def disclosure(topic, security, ctx):
            if not with_report:
                return no_event(topic, security, ctx)
            card = EvidenceCard(**{**report.to_dict(), "source": "reports"})
            return FetchResult(topic=topic.value, status=DataStatus.OK, provider="reports", cards=[card])

        spec = fake_spec(change_pct=1.0)
        spec.providers = [Reports("reports", {
            Topic.PRICE: price_answer(1.0), Topic.INDEX: price_answer(1.0), Topic.DISCLOSURE: disclosure,
            Topic.MARKET_ALERT: no_event,
        })]
        deck = collect(spec, make_ctx(day_state))
        add_financial_background(spec, deck, day_state)
        return spec, deck

    day_state = {}
    spec, deck = run_day(day_state, with_report=True)
    table = build_user_prompt(spec, deck, spec.securities[0], TRADE_DATE)
    assert "삼성전자 매출액(연결·누적) | 900원" in table and "배경 자료" not in table
    yoy = next(card for card in deck.for_owner("KR:005930") if card.metric == "fin:revenue_yoy")
    assert all(name.startswith("E") for name in yoy.inputs)
    spec, deck = run_day(day_state, with_report=False)
    table = build_user_prompt(spec, deck, spec.securities[0], TRADE_DATE)
    assert "삼성전자 매출액(연결·누적) | 900원" in table and "배경 자료(오늘의 변화 아님)" in table
    issue = {"expires_on": "2027-01-08"}
    assert triage(Settings(), deck, spec.securities[0], TRADE_DATE, issue).level == "quiet"


# -- 주식노트 (PDF note) ----------------------------------------------------------
from src.change_report.stocknote import charts as note_charts  # noqa: E402
from src.change_report.stocknote import publish as note_publish  # noqa: E402
from src.change_report.stocknote.glossary import find_terms, load_glossary  # noqa: E402
from src.change_report.stocknote.lock import lock_hash, verify_note  # noqa: E402
from src.change_report.stocknote.notion import NotionArchive  # noqa: E402
from src.change_report.stocknote.render import render_html  # noqa: E402
from src.change_report.stocknote.sources import is_allowed, load_registry, status_of  # noqa: E402
from src.change_report.stocknote.tokens import resolve, stray_numbers  # noqa: E402

FAKE_REGISTRY = {"fake": {"status": "허용", "use": "테스트"}}


def note_for(tmp_path, registry=None, llm=None):
    outcome = run_once(tmp_path, RecordingPost(), dry_run=True, llm=llm)
    deck = collect(fake_spec(), make_ctx())
    from src.change_report.stocknote.note import build_note

    return build_note(
        fake_spec(), deck, TRADE_DATE, datetime(2026, 12, 8, 18, 5, tzinfo=KST), outcome.analyses,
        report_key="KR|2026-12-08|v1", locked_at="2026-12-08T18:05:00+09:00",
        registry=FAKE_REGISTRY if registry is None else registry,
    )


def test_tokens_resolve_cards_and_flag_numbers_typed_by_the_ai():
    deck = collect(fake_spec(), make_ctx())
    text, problems = resolve("등락률은 {{E4.value}}, 표시는 {{E4}}, 이름은 {{E4.label}}", deck.get)
    assert problems == [] and "+10.00%, 표시는 +10.00%[E4], 이름은 등락률" in text
    assert stray_numbers("등락률은 {E4}이고 {{E3.value}}였다") == []
    assert stray_numbers("등락률은 10%였다") == ["10%였다"]
    assert resolve("{{E99}} 값", deck.get)[1] == ["없는 카드: E99"]


def test_source_registry_blocks_unknown_and_banned_sources():
    registry = load_registry()
    assert is_allowed("OpenDART", registry) and not is_allowed("구글 뉴스 RSS", registry)
    assert status_of("처음 보는 공급원", registry) == "미확인" and not is_allowed("언론사 RSS", registry)


def test_note_numbers_come_from_cards_and_lock_detects_edits(tmp_path):
    note = note_for(tmp_path)
    stock = note["stocks"][0]
    assert note["report_id"] == "KR-2026-12-08-DAILY-V1" and stock["verdict"] == "상승"
    assert "+10.00%[E4]" in stock["changes"][0]["text"] and note["problems"] == []
    assert verify_note(note) and note["lock"]["hash"] == lock_hash(note["report_id"], note["stocks"])
    stock["verdict"] = "하락"  # an edit after the lock
    assert not verify_note(note)


def test_note_drops_cards_and_sentences_from_unapproved_sources(tmp_path):
    note = note_for(tmp_path, registry={})  # "fake" is not listed -> 미확인 -> blocked
    stock = note["stocks"][0]
    assert stock["cards"] == [] and note["sources"] == []
    assert not any("[E" in line for line in note["market"]["lines"])
    assert stock["changes"] == [] and any("허용되지 않은 출처" in problem for problem in note["problems"])
    assert {item["status"] for item in note["excluded_cards"]} == {"미확인"}


def test_glossary_explains_each_term_that_appears_once_at_two_depths():
    glossary = load_glossary()
    found = find_terms(["MTS로 주문했다. 공시가 나왔다. MTS 화면", "볼린저 밴드 아래", "PERIOD는 무관"], glossary)
    assert [term.id for term in found] == ["mts", "disclosure", "bollinger"]
    assert [term.level for term in found] == ["short", "short", "long"]
    assert found[2].long and found[2].chart == "bollinger"


def test_charts_are_computed_from_raw_rows():
    stock, index = price_frame(rows=40), price_frame(rows=40, closes=[200.0] * 39 + [202.0])
    relative = note_charts.relative_chart(stock, index, "삼성전자")
    assert relative["series"][0]["values"][-1] == 10.0 and relative["series"][1]["values"][-1] == 1.0
    band = note_charts.bollinger_chart(stock, "삼성전자")
    assert band["series"][0]["values"][-1] == 110.0 and band["series"][2]["values"][-1] > 100.5
    assert note_charts.relative_chart(None, index, "x") is None and note_charts.bollinger_chart(price_frame(rows=5, closes=[1.0] * 5), "x") is None
    assert note_charts.render_svg(relative).startswith("<svg") and "polyline" in note_charts.render_svg(band)


def test_render_html_shows_verdicts_terms_and_lock(tmp_path):
    note = note_for(tmp_path)
    page = render_html(note, css="")
    assert "여의도 수첩" in page and "삼성전자" in page and '<sup class="ref">E4</sup>' in page
    assert "용어 풀이" in page and "<b>종가</b>" in page and page.count("<b>종가</b>") == 1
    assert note["lock"]["hash"][:16] in page and "<script" not in page


class FileRecordingPost(RecordingPost):
    """Telegram stand-in that also accepts sendDocument."""

    def __init__(self, ok=True, document_ok=True):
        super().__init__(ok)
        self.document_ok, self.documents = document_ok, []

    def __call__(self, url, json=None, data=None, files=None, timeout=None):
        if files is not None:
            self.documents.append({"url_kind": url.rsplit("/", 1)[-1], "data": data, "name": files["document"][0]})
            return FakeResponse(payload={"ok": self.document_ok}, status_code=200 if self.document_ok else 500)
        return super().__call__(url, json=json, timeout=timeout)


def fake_pdf(monkeypatch):
    def writer(html_text, out_path, timeout_ms=60000):
        out_path.write_bytes(b"%PDF-1.4 fake")
        return out_path

    monkeypatch.setattr(note_publish, "html_to_pdf", writer)


def test_pdf_note_is_sent_once_with_a_short_summary(tmp_path, monkeypatch):
    fake_pdf(monkeypatch)
    monkeypatch.setattr(runner, "_sleep", lambda seconds: None)
    post = FileRecordingPost()
    outcome = run_once(tmp_path, post)
    assert outcome.status == "sent" and outcome.delivery_format == "pdf"
    assert len(post.payloads) == 1 and "오늘의 판정" in post.payloads[0]["text"]  # header only, no long text
    assert len(post.documents) == 1 and post.documents[0]["url_kind"] == "sendDocument"
    assert post.documents[0]["name"] == "여의도 수첩 2026-12-08.pdf" and "삼성전자 상승" in post.documents[0]["data"]["caption"] and "여의도 수첩" in post.documents[0]["data"]["caption"] and "주식노트" not in post.documents[0]["data"]["caption"]
    state = Store(tmp_path).load_state()
    entry = state["stocknote"]["KR-2026-12-08-DAILY-V1"]
    assert entry["telegram"] and entry["pdf"] == "notes/여의도 수첩 2026-12-08.pdf"
    assert (tmp_path / "notes" / "KR-2026-12-08-DAILY-V1.json").exists()
    delivery = [record for record in Store(tmp_path).iter_records() if record["type"] == "delivery"][0]
    assert delivery["format"] == "pdf" and delivery["note_id"] == "KR-2026-12-08-DAILY-V1"
    # A second run the same day sends nothing again.
    assert run_once(tmp_path, post).status == "skipped" and len(post.documents) == 1


def test_pdf_failure_falls_back_to_the_text_report(tmp_path, monkeypatch):
    fake_pdf(monkeypatch)
    monkeypatch.setattr(runner, "_sleep", lambda seconds: None)
    post = FileRecordingPost(document_ok=False)
    outcome = run_once(tmp_path, post)
    assert outcome.status == "sent" and outcome.delivery_format == "text"
    assert len(post.payloads) >= 2 and "+10.00%[E4]" in post.payloads[1]["text"]
    # Without a PDF renderer the plain report still goes out.
    other = tmp_path / "other"
    monkeypatch.setattr(note_publish, "html_to_pdf", lambda *args, **kwargs: None)
    plain = run_once(other, FileRecordingPost(), settings=Settings(
        data_dir=other, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off", hermes_enabled=False))
    assert plain.delivery_format == "text" and any("PDF를 만들지 못해" in note for note in plain.notes)


def test_lock_mismatch_never_publishes_a_pdf(tmp_path, monkeypatch):
    fake_pdf(monkeypatch)
    note = note_for(tmp_path)
    files = note_publish.make_files(note, tmp_path, locked_hash="0" * 64)
    assert files.pdf_path is None and "판정 잠금 불일치" in files.problems[0]


def test_send_time_wait_is_bounded_and_same_day_only():
    waits = []
    original, runner._sleep = runner._sleep, waits.append
    try:
        spec = fake_spec()
        assert runner._wait_for_send_time(spec, "20:30", TRADE_DATE, datetime(2026, 12, 8, 19, 30, tzinfo=KST)) == 3600
        assert runner._wait_for_send_time(spec, "20:30", TRADE_DATE, datetime(2026, 12, 8, 20, 45, tzinfo=KST)) == 0
        assert runner._wait_for_send_time(spec, "20:30", TRADE_DATE, datetime(2026, 12, 9, 8, 0, tzinfo=KST)) == 0
        assert runner._wait_for_send_time(spec, "", TRADE_DATE, datetime(2026, 12, 8, 19, 0, tzinfo=KST)) == 0
    finally:
        runner._sleep = original
    assert waits == [3600]


class FakeNotion:
    def __init__(self, fail_upload=False):
        self.calls, self.fail_upload = [], fail_upload

    def post(self, url, headers=None, json=None, files=None, timeout=None):
        self.calls.append({"url": url, "json": json, "files": bool(files), "headers": headers})
        if url.endswith("/file_uploads"):
            return FakeResponse(payload={"id": "up1", "status": "pending"}, status_code=500 if self.fail_upload else 200)
        if url.endswith("/send"):
            return FakeResponse(payload={"id": "up1", "status": "uploaded"})
        return FakeResponse(payload={"id": "page1"})

    def patch(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "files": False, "headers": headers})
        return FakeResponse(payload={}, status_code=500 if self.fail_append else 200)

    fail_append = False


def test_long_notion_note_is_appended_in_parts_not_cut(tmp_path):
    note = note_for(tmp_path)
    note["stocks"][0]["changes"] = [{"text": f"사실 {n}"} for n in range(200)]
    http = FakeNotion()
    assert NotionArchive("secret", "parent", http=http).save(note, None) == "page1"
    parts = [call["json"]["children"] for call in http.calls]
    assert len(parts) == 3 and all(len(part) <= 100 for part in parts)
    texts = [block[block["type"]]["rich_text"][0]["text"]["content"] for part in parts for block in part]
    assert [text for text in texts if text.startswith("사실 ")] == [f"사실 {n}" for n in range(200)]
    assert note["disclaimer"] in texts and texts[-1].startswith("보고서 번호")
    # A failed append keeps the page: creating it again would leave two pages for one day.
    http = FakeNotion()
    http.fail_append = True
    assert NotionArchive("secret", "parent", http=http).save(note, None) == "page1" and len(http.calls) == 2


def test_notion_page_gets_pdf_and_text_and_is_created_once(tmp_path, monkeypatch):
    fake_pdf(monkeypatch)
    note = note_for(tmp_path)
    files = note_publish.make_files(note, tmp_path, note["lock"]["hash"])
    state = {}
    entry = note_publish.record(state, note, files, tmp_path, datetime(2026, 12, 8, 20, 0, tzinfo=KST))
    http = FakeNotion()
    archive = NotionArchive("secret", "parent", http=http)
    assert note_publish.save_to_notion(entry, note, archive, tmp_path) == "page1"
    page_call = http.calls[-1]
    assert page_call["json"]["parent"] == {"page_id": "parent"} and page_call["headers"]["Notion-Version"]
    kinds = [block["type"] for block in page_call["json"]["children"]]
    assert kinds[0] == "pdf" and "heading_2" in kinds and "bulleted_list_item" in kinds
    assert note_publish.save_to_notion(entry, note, archive, tmp_path) is None and len(http.calls) == 3  # not twice

    # A failed save is retried at a later run, a limited number of times.
    failing_state = {}
    entry2 = note_publish.record(failing_state, note, files, tmp_path, datetime(2026, 12, 8, 20, 0, tzinfo=KST))
    broken = NotionArchive("secret", "parent", http=FakeNotion(fail_upload=True))
    assert note_publish.save_to_notion(entry2, note, broken, tmp_path) is None and entry2["notion_tries"] == 1
    assert note_publish.retry_notion(failing_state, archive, tmp_path) == ["노션에 늦게 저장함: KR-2026-12-08-DAILY-V1"]
    assert not NotionArchive("", "").configured


# -- 기사 요약 (news for the market explanation) -----------------------------------
from src.change_report.stocknote import news as note_news  # noqa: E402

RSS = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>t</title>
<item><title>삼성전자, 반도체 수출 늘어</title><link>https://news.test/a/1</link><pubDate>Tue, 08 Dec 2026 17:00:00 +0900</pubDate></item>
<item><title>코스피 하락 마감</title><link>https://news.test/a/2</link><pubDate>Tue, 08 Dec 2026 16:00:00 +0900</pubDate></item>
<item><title>연예 소식</title><link>https://news.test/a/3</link><pubDate>Tue, 08 Dec 2026 16:30:00 +0900</pubDate></item>
<item><title>코스피 어제 기사</title><link>https://news.test/a/4</link><pubDate>Mon, 07 Dec 2026 10:00:00 +0900</pubDate></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>환율 급등</title><link href="https://news.test/b/1"/>
<updated>2026-12-08T17:30:00+09:00</updated><summary>&lt;p&gt;요약&lt;/p&gt;</summary></entry></feed>"""
ARTICLE = """<html><head><script>var x=1;</script></head><body><nav>메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴 메뉴</nav>
<div id="articletxt">삼성전자의 지난달 반도체 수출은 1,234억 달러로 집계됐다고 산업통상자원부가 밝혔다. 전년 같은 달보다 크게 늘어난 수치다.<br>
업계에서는 메모리 가격 상승이 이어지고 있다며 다음 분기에도 수출 증가가 계속될 것으로 내다봤다. 다만 환율 변동은 변수로 꼽혔다.<br>
한 증권사 연구원은 반도체 업황 회복이 본격화하고 있다고 평가했다. 투자자들의 관심도 다시 커지고 있다는 분석이 나왔다.<br>
무단 전재 및 재배포 금지</div><footer>회사 소개 회사 소개 회사 소개 회사 소개 회사 소개 회사 소개 회사 소개</footer></body></html>"""


class FakeWeb:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append(url)
        if url not in self.pages:
            return FakeResponse(payload={}, status_code=404)
        response = FakeResponse(payload={}, status_code=200)
        response.text, response.encoding = self.pages[url], "utf-8"
        return response


def news_registry(body="허용"):
    return {
        "테스트일보": {"kind": "news", "status": "허용", "body": body, "rss": ["https://news.test/rss"]},
        "막힌일보": {"kind": "news", "status": "금지", "body": "허용", "rss": ["https://blocked.test/rss"]},
        "OpenDART": {"status": "허용"},
    }


def summary_llm(sentences):
    return ScriptedLLM({"news": {"summary": sentences, "stocks": ["삼성전자", "남의회사"]}, "news_picks": lambda user: {"picks": [{"article": n, "same": [], "why": ""} for n in (1, 2)]}})


def test_feed_parsing_and_article_text():
    items = note_news.parse_feed(RSS)
    assert [item["link"] for item in items][:2] == ["https://news.test/a/1", "https://news.test/a/2"]
    atom = note_news.parse_feed(ATOM)
    assert atom[0]["link"] == "https://news.test/b/1" and atom[0]["description"] == "요약"
    assert note_news.parse_feed("not xml") == []
    text = note_news.extract_article_text(ARTICLE)
    assert "1,234억 달러" in text and "메뉴" not in text and "재배포" not in text and "var x" not in text
    assert note_news.unsupported_numbers("수출은 1,234억 달러, 증가율 15%", text) == ["15"]


def test_article_text_keeps_paragraphs_after_a_nested_photo_block():
    # 매일경제: the articleBody <div> opens with a nested photo <div>; text used to be cut at its </div>.
    page = (
        '<div class="news_cnt_detail_wrap" itemprop="articleBody"><div class="thumb_area"><figure><div class="thumb">'
        '<img src="x.jpg"></div></figure></div>'
        "<p>코레일 노사 간 임금·단체협약 협상이 노조의 파업을 목전에 두고 막판까지 이어지고 있는 상황입니다.</p>"
        "<p>로그인하고 더 다양한 뉴스 서비스를 이용해 보세요. 스크랩, 광고 없이 보기, 기자 구독 기능.</p>"
        '</div><div class="box_editor_wrap"><p>이 기자의 다른 기사 목록을 보여 주는 영역이며 본문이 아닌 부분입니다.</p></div>'
    )
    text = note_news.extract_article_text(page)
    assert text.startswith("코레일 노사") and "로그인" not in text and "다른 기사" not in text


def test_notion_parent_accepts_a_pasted_link():
    from src.change_report.settings import notion_page_id

    page = "2a1b3c4d5e6f47a8b9c0d1e2f3a4b5c6"
    link = "https://www.notion.so/ws/%EB%A9%80%EB%A6%B0-%EB%85%B8%ED%8A%B8-" + page + "?source=copy_link"
    assert notion_page_id(link) == page
    assert notion_page_id("2a1b3c4d-5e6f-47a8-b9c0-d1e2f3a4b5c6") == page
    assert notion_page_id(page.upper()) == page
    assert notion_page_id("https://www.notion.so/" + page + "?pvs=4") == page
    assert notion_page_id("") == ""


def test_correction_excerpt_stops_before_the_cover_page():
    from src.change_report.event_cards import correction_excerpt

    insider = ("정정사항 항 목 정정사유 정 정 전 정 정 후 3. 특정증권등의 소유상황 보고사유 단순 오기 "
               "주식매수청구권 행사(+) 주식매수선택권(+) 임원ㆍ주요주주 특정증권등 소유상황보고서 증권선물위원회 귀중 "
               "보고의무발생일 : 2026년 12월 07일 보고자 : 홍길동 생년월일 680110 주소 경기도")
    excerpt = correction_excerpt(insider)
    assert excerpt.startswith("정정사항") and "주식매수선택권(+)" in excerpt
    assert "680110" not in excerpt and "홍길동" not in excerpt and "귀중" not in excerpt
    issue = "정정사항 항 목 정정사유 정 정 전 정 정 후 9. 납입일 2026년 12월 23일 2026년 12월 30일 주요사항보고서 금융위원회 귀중 2026 년"
    assert correction_excerpt(issue).endswith("2026년 12월 30일 주요사항보고서 금융위원회")


def test_feed_times_are_always_timezone_aware():
    # 매일경제 writes "+09:00"; email.utils alone returns a naive time, which crashed the comparison.
    mk = note_news._parse_time("Thu, 10 Dec 2026 00:09:38 +09:00")
    assert mk is not None and mk.utcoffset() == timedelta(hours=9) and mk.hour == 0
    assert note_news._parse_time("Wed, 09 Dec 2026 23:42:51 +0900").utcoffset() == timedelta(hours=9)
    assert note_news._parse_time("2026-12-09T10:00:00").utcoffset() == timedelta(hours=9)
    assert note_news._parse_time("2026-12-09T01:00:00Z").utcoffset() == timedelta(0)
    assert note_news._parse_time("not a date") is None


def test_news_desk_reads_only_allowed_outlets_and_checks_numbers():
    web = FakeWeb({"https://news.test/robots.txt": "User-agent: *\nDisallow: /a/2\n", "https://news.test/rss": RSS,
                   "https://news.test/a/1": ARTICLE, "https://news.test/a/2": ARTICLE})
    llm = summary_llm(["삼성전자 반도체 수출은 1,234억 달러였습니다.", "수출이 15% 늘었습니다.", "업황 회복 평가가 나왔습니다."])
    desk = note_news.NewsDesk(news_registry(), llm, "m", UsageLedger(), http_get=web)
    since, until = datetime(2026, 12, 7, 15, 30, tzinfo=KST), datetime(2026, 12, 8, 19, 40, tzinfo=KST)
    result = desk.collect(since, until, ["삼성전자", "GS"])
    titles = [item["title"] for item in result["items"]]
    assert titles == ["삼성전자, 반도체 수출 늘어", "코스피 하락 마감"]  # held stock first; old and off-topic dropped
    first, second = result["items"]
    assert first["summary"] == ["삼성전자 반도체 수출은 1,234억 달러였습니다.", "업황 회복 평가가 나왔습니다."]
    assert first["stocks"] == ["삼성전자"] and first["body_used"]
    assert second["summary"] == [] and not second["body_used"]  # robots.txt disallows that article
    assert "https://blocked.test/rss" not in web.calls
    assert any("기사에 없는 숫자(15)" in note for note in result["notes"])
    assert any("robots.txt가 막아" in note for note in result["notes"])
    assert [call["role"] for call in llm.calls] == ["news_picks", "news"]


def rss_of(outlet, rows):
    """rows: (title, minute) -> a feed on 2026-12-08, 17:MM."""
    return '<rss version="2.0"><channel>' + "".join(
        f"<item><title>{title}</title><link>https://{outlet}.test/{minute}</link>"
        f"<pubDate>Tue, 08 Dec 2026 17:{minute:02d}:00 +0900</pubDate></item>" for title, minute in rows) + "</channel></rss>"


def two_outlets(llm):
    """Real 2026-12-11 titles: the same news came twice from one outlet and from another."""
    web = FakeWeb({
        "https://a.test/robots.txt": "", "https://b.test/robots.txt": "",
        "https://a.test/rss": rss_of("a", [("이재용 장남 ‘전쟁통 중동’ 파견간다…UAE 아크부대 통역관으로 주가", 18),
                                           ("이재용 장남 이지호, 중동 아크부대 간다 주가", 2),
                                           ("한투금융, 카디프생명 산다 … 숙원이던 보험업 진출 상장", 36)]),
        "https://b.test/rss": rss_of("b", [("한국투자금융지주, 카디프생명 인수 계약 상장", 45),
                                           ("[속보] 코스피 급락에 매도 사이드카 발동", 50),
                                           ("코스피 &apos;매도 사이드카&apos; 울렸는데…8% 치솟은 &apos;이 회사&apos; [종목+]", 5)]),
    })
    registry = {name: {"kind": "news", "status": "허용", "body": "허용", "rss": [f"https://{name}.test/rss"]} for name in "ab"}
    return note_news.NewsDesk(registry, llm, "m", UsageLedger(), http_get=web)


SINCE, UNTIL = datetime(2026, 12, 7, 15, 30, tzinfo=KST), datetime(2026, 12, 8, 19, 40, tzinfo=KST)


def pick(article, same=(), why="", section="주식시장"):
    return {"section": section, "article": article, "same": list(same), "why": why}


def test_the_ai_picks_few_important_stories_in_its_own_order():
    # Newest first: 1 속보, 2 b카디프, 3 a카디프, 4 이재용(18), 5 이 회사, 6 이재용(02).
    llm = ScriptedLLM({"news_picks": {"picks": [pick(2, [3, 99], "까닭"), pick(4, section="내 종목"), pick(6), pick(3), pick(0), pick(50)]}})
    desk = two_outlets(llm)
    items = desk.headlines(SINCE, UNTIL, ["삼성전자"])
    assert [item.url for item in items] == ["https://a.test/18", "https://b.test/45"]  # 내 종목 first; repeats and bad numbers ignored
    assert [other["url"] for other in items[0].also] == ["https://a.test/2"]  # joined by title though the AI missed it
    assert [other["url"] for other in items[1].to_dict()["also"]] == ["https://a.test/36"] and items[1].why == "까닭"
    assert "관심 종목: 삼성전자" in llm.calls[0]["user"] and "최대 6건" in llm.calls[0]["user"]
    assert [item.to_dict()["section"] for item in items] == ["내 종목", "주식시장"]
    desk.max_articles, desk.carried = 1, ["어제 실은 제목"]
    assert len(desk.headlines(SINCE, UNTIL, ["삼성전자"])) == 1 and "- 어제 실은 제목" in llm.calls[1]["user"]


def test_news_selection_falls_back_to_the_rules():
    for answer in (LLMError("down", "timeout"), {"picks": []}, {"picks": [pick(99)]}):
        desk = two_outlets(ScriptedLLM({"news_picks": answer}))
        urls = [item.url for item in desk.headlines(SINCE, UNTIL, ["삼성전자"])]
        assert urls == ["https://b.test/50", "https://b.test/45", "https://a.test/36", "https://a.test/18", "https://b.test/5"]
        assert any("AI 기사 고르기 실패" in note for note in desk.notes)
    desk = two_outlets(None)
    desk.max_articles = 3  # 이재용 stories carry the held stock: they keep their place next to the newest market news
    assert [(item.url, item.section) for item in desk.headlines(SINCE, UNTIL, ["이재용"])] == [
        ("https://a.test/18", "내 종목"), ("https://b.test/50", "주식시장"), ("https://b.test/45", "주식시장")]


def test_different_numbers_or_a_shared_topic_are_not_the_same_story():
    from src.change_report.stocknote.news_picks import same_title

    assert same_title("석유가격 반년만에 60원 인하…휘발유 1724원, 경유 1713원", "5개월만에 석유최고가격 인하… 휘발유 1724원·경유 1713원")
    assert not same_title("코스피 '매도 사이드카' 울렸는데…8% 치솟은 '이 회사' [종목+]", "[속보] 코스피 급락에 매도 사이드카 발동")
    assert not same_title("삼성전자 3분기 실적 발표", "SK하이닉스 4분기 실적 발표")


def test_a_short_latin_name_must_stand_alone():
    for text in ("GS, 3분기 실적 발표", "지주사 GS가 배당을 늘렸다", "허태수 GS 회장", "(GS)"):
        assert note_news.mentions("GS", text), text
    for text in ("GS샵, 소비자중심경영 인증", "GS건설 수주", "LGS", "GS25 행사", "GS&P"):
        assert not note_news.mentions("GS", text), text
    assert note_news.mentions("K9", "K9자주포 수출") and note_news.mentions("HBM", "HBM4 양산")


def test_news_starts_where_the_last_note_stopped(tmp_path, monkeypatch):
    seen = []

    class FakeDesk:
        def __init__(self, *args, **kwargs):
            pass

        def collect(self, since, until, names):
            seen.append(since)
            return {"status": "ok", "notes": [], "items": []}

    monkeypatch.setattr(runner, "NewsDesk", FakeDesk)
    monkeypatch.setattr(note_publish, "html_to_pdf", lambda *args, **kwargs: None)
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=False, news_enabled=True)
    first = datetime(2026, 12, 8, 20, 5, tzinfo=KST)
    run_once(tmp_path, RecordingPost(), now=first, settings=settings)
    saved = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    saved["stocknote"] = {"KR-2026-12-07-DAILY-V1": {"created": "2026-12-07T20:05:06+09:00"}}
    saved["sent"] = {}
    assert note_publish.news_titles(tmp_path, "KR-2026-12-08-DAILY-V1") == [] == note_publish.news_titles(tmp_path, "none")
    (tmp_path / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    run_once(tmp_path, RecordingPost(), now=first, settings=settings, force=True)
    assert [(since.day, since.hour) for since in seen] == [(7, 15), (7, 20)]


def test_news_titles_only_when_body_is_not_allowed():
    web = FakeWeb({"https://news.test/robots.txt": "", "https://news.test/rss": RSS})
    llm = summary_llm(["요약"])
    desk = note_news.NewsDesk(news_registry(body="금지"), llm, "m", http_get=web)
    result = desk.collect(datetime(2026, 12, 7, 15, 30, tzinfo=KST), datetime(2026, 12, 8, 19, 40, tzinfo=KST), ["삼성전자"])
    assert len(result["items"]) == 2 and llm.calls == [] and "https://news.test/a/1" not in web.calls
    assert note_news.NewsDesk({}, llm).collect(datetime.now(KST), datetime.now(KST), [])["status"] == "no_sources"


def test_news_reaches_the_note_only_after_the_lock_and_never_the_verdict(tmp_path, monkeypatch):
    seen = {}

    class FakeDesk:
        def __init__(self, registry, llm, model, ledger, max_articles=12, keywords=None):
            pass

        def collect(self, since, until, names):
            seen["logged"] = [record["type"] for record in Store(tmp_path).iter_records()]
            seen["since"] = since
            return {"status": "ok", "notes": [], "items": [{
                "outlet": "테스트일보", "title": "반도체 수출 늘어", "url": "https://news.test/a/1",
                "published": "2026-12-08T17:00", "summary": ["기사 요약 문장입니다."], "stocks": ["삼성전자"],
                "body_used": True}]}

    monkeypatch.setattr(runner, "NewsDesk", FakeDesk)
    monkeypatch.setattr(note_publish, "html_to_pdf", lambda *args, **kwargs: None)
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=False, news_enabled=True)
    llm = ScriptedLLM({"analyst": analyst_answer(), "reviewer": reviewer_answer()})
    outcome = run_once(tmp_path, RecordingPost(), settings=settings, llm=llm)
    assert seen["logged"] == ["verdict", "decision_lock"] and seen["since"].hour == 15
    assert outcome.note["news"]["items"][0]["title"] == "반도체 수출 늘어"
    assert all("반도체 수출" not in call["user"] for call in llm.calls)
    page = render_html(outcome.note, css="")
    assert "오늘의 기사" in page and "판정에는 쓰지 않았습니다" in page and "https://news.test/a/1" in page


# -- per-stock special tracking -------------------------------------------------
import io as _io  # noqa: E402
import zipfile as _zipfile  # noqa: E402

from src.change_report.providers.sector import CRACK, SectorProvider  # noqa: E402
from src.change_report.tracking import Profiles, StockProfile, load_profiles  # noqa: E402

GS = Security(market="KR", code="078930", name="GS")
EIA_ROWS = {
    "RBRTE": [("2026-12-04", 70.0), ("2026-12-03", 72.0)],
    "RWTC": [("2026-12-04", 66.0), ("2026-12-03", 67.0)],
    "EER_EPMRU_PF4_Y35NY_DPG": [("2026-12-04", 2.0), ("2026-12-03", 2.1)],
    "EER_EPD2DXL0_PF4_Y35NY_DPG": [("2026-12-04", 2.5), ("2026-12-03", 2.4)],
}


class FakeEia:
    def __init__(self):
        self.calls = []

    def __call__(self, url, params=None, timeout=None):
        series = params["facets[series][]"]
        self.calls.append(series)
        rows = [{"period": day, "value": str(value)} for day, value in EIA_ROWS.get(series, [])]
        return FakeResponse(payload={"response": {"data": rows}})


def test_tracking_profile_covers_the_watchlist():
    profiles = load_profiles()
    for code, _name in parse_watchlist(markets_default_watchlist()):
        assert profiles.get(code).keywords, code
    assert ["GS칼텍스", "지에스칼텍스"] in profiles.related_companies()["078930"]
    assert profiles.get("010950").eia and not profiles.get("005930").eia
    assert all(item["reason"] for profile in profiles.stocks.values() for item in profile.untracked)


def markets_default_watchlist():
    from src.change_report import settings as settings_module

    return settings_module.DEFAULT_KR_WATCHLIST


def test_sector_provider_builds_oil_cards_and_crack_proxy():
    profiles = Profiles({"078930": StockProfile(code="078930", name="GS", eia=["RBRTE", CRACK]),
                         "005930": StockProfile(code="005930", untracked=[{"item": "메모리 가격", "reason": "유료"}])})
    web = FakeEia()
    provider = SectorProvider(profiles, "key", http_get=web)
    result = provider.fetch(Topic.SECTOR, GS, make_ctx())
    assert result.status == DataStatus.OK
    cards = {card.metric: card for card in result.cards}
    assert cards["sector:RBRTE"].value == 70.0 and cards["sector:RBRTE"].as_of == "2026-12-04"
    assert round(cards["sector:RBRTE_change"].value, 2) == round((70 / 72 - 1) * 100, 2)
    crack = (2 * 2.0 * 42 + 2.5 * 42) / 3 - 70.0
    assert round(cards[f"sector:{CRACK}"].value, 4) == round(crack, 4)
    assert all(not card.is_new for card in result.cards)  # background, never a new event
    # Each series is fetched once per run even when two stocks use it.
    provider.fetch(Topic.SECTOR, GS, make_ctx())
    assert web.calls.count("RBRTE") == 1
    samsung = provider.fetch(Topic.SECTOR, SAMSUNG, make_ctx())
    assert samsung.status == DataStatus.UNSUPPORTED and "메모리 가격" in samsung.detail
    assert SectorProvider(profiles, "").fetch(Topic.SECTOR, GS, make_ctx()).status == DataStatus.NO_PERMISSION


# -- monthly official statistics (관세청, KOSIS) ------------------------------------
from src.change_report.formatting import format_evidence_line, format_value  # noqa: E402
from src.change_report.providers.monthly import CUSTOMS_URL, KOSIS_URL, SEEN_KEY  # noqa: E402

S_OIL = Security(market="KR", code="010950", name="S-Oil")
MEMORY = {"hs": "854232", "flow": "export", "label": "메모리 반도체"}
MEMORY_WITH_MODULES = {"hs": ["854232", "8473304060"], "flow": "export", "label": "메모리 반도체"}
CRUDE = {"hs": "2709", "flow": "import", "label": "원유", "unit_price": True}
SEMI_INDEX = {"org": "101", "tbl": "DT_1F02001", "obj": ["00", "C261"], "itm": "T10", "label": "반도체 생산지수"}


def customs_xml(rows, code="00"):
    items = "".join(
        f"<item><year>{year}</year><hsCode>{hs}</hsCode><statKor>품목</statKor><expDlr>{exp}</expDlr>"
        f"<expWgt>{exp_w}</expWgt><impDlr>{imp}</impDlr><impWgt>{imp_w}</impWgt><balPayments>0</balPayments></item>"
        for year, hs, exp, exp_w, imp, imp_w in rows
    )
    return (f"<response><header><resultCode>{code}</resultCode><resultMsg>NORMAL SERVICE.</resultMsg></header>"
            f"<body><items>{items}</items></body></response>").encode("utf-8")


class FakeMonthly:
    """Customs XML by (hs, block start) and KOSIS JSON rows by itm."""

    def __init__(self, customs=None, kosis=None):
        self.customs, self.kosis, self.calls = customs or {}, kosis or {}, []

    def __call__(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params)))
        if url == CUSTOMS_URL:
            rows = [row for row in self.customs.get(params["hsSgn"], [])
                    if row[0] == "총계" or params["strtYymm"] <= row[0].replace(".", "") <= params["endYymm"]]
            return FakeResponse(content=customs_xml(rows))
        if url == KOSIS_URL:
            return FakeResponse(payload=self.kosis.get(params["itmId"], []))
        raise AssertionError(url)


def monthly_profiles():
    return Profiles({
        "005930": StockProfile(code="005930", customs=[MEMORY], kosis=[SEMI_INDEX]),
        "010950": StockProfile(code="010950", customs=[CRUDE]),
    })


MONTHLY_WEB = dict(
    customs={
        "854232": [("2026.11", "854232", 15e9, 1, 0, 0), ("2026.10", "854232", 14e9, 1, 0, 0),
                   ("2025.11", "854232", 10e9, 1, 0, 0), ("총계", "", 39e9, 3, 0, 0)],
        # Sub-codes only: summed per month.
        "2709": [("2026.11", "2709000010", 0, 0, 4e9, 6e9), ("2026.11", "2709000020", 0, 0, 1e9, 1e9),
                 ("2026.10", "2709000010", 0, 0, 5e9, 7e9)],
    },
    kosis={"T10": [
        {"PRD_DE": "202510", "DT": "150.0", "LST_CHN_DE": "2025-11-28"},
        {"PRD_DE": "202609", "DT": "170.0", "LST_CHN_DE": "2026-10-31"},
        {"PRD_DE": "202610", "DT": "180.0", "LST_CHN_DE": "2026-11-30"},
    ]},
)


def test_monthly_stats_build_latest_month_cards_with_year_on_year():
    web = FakeMonthly(**MONTHLY_WEB)
    provider = SectorProvider(monthly_profiles(), "", http_get=web, customs_key="a%2Bb", kosis_key="k")
    result = provider.fetch(Topic.SECTOR, SAMSUNG, make_ctx())
    assert result.status == DataStatus.OK
    cards = {card.metric: card for card in result.cards}
    export = cards["sector:customs:854232:exp"]
    assert export.as_of == "2026-11" and export.value == 150.0 and format_value(export) == "150.0억 달러"
    assert export.source == "관세청 수출입실적" and export.kind == "observed"
    assert round(cards["sector:customs:854232:exp_yoy"].value, 6) == 50.0
    index = next(card for card in result.cards if card.source == "KOSIS" and card.kind == "observed")
    assert index.as_of == "2026-10" and index.value == 180.0 and index.published_at == "2026-11-30"
    assert round(next(card for card in result.cards if card.metric.endswith("_yoy") and card.source == "KOSIS").value, 6) == 20.0
    # The encoded portal key is decoded once; the current month is never asked for.
    customs_calls = [params for url, params in web.calls if url == CUSTOMS_URL]
    assert customs_calls[0]["serviceKey"] == "a+b" and customs_calls[0]["endYymm"] == "202611"
    assert customs_calls[1]["endYymm"] == "202511" and customs_calls[1]["strtYymm"] == "202412"
    kosis_params = next(params for url, params in web.calls if url == KOSIS_URL)
    assert kosis_params["objL1"] == "00" and kosis_params["objL2"] == "C261" and kosis_params["prdSe"] == "M"
    # Monthly numbers are background: never events, so they cannot raise a verdict trigger.
    assert all(card.kind != "event" and card.topic == "sector" for card in result.cards)


def test_customs_never_adds_a_code_and_its_own_sub_codes_twice():
    web = FakeMonthly(customs={"854232": [("2026.11", "854232", 10e9, 1, 0, 0), ("2026.11", "8542321010", 6e9, 1, 0, 0),
                                          ("2026.11", "8542329000", 4e9, 1, 0, 0)]})
    provider = SectorProvider(monthly_profiles(), "", http_get=web, customs_key="k")
    cards = {card.metric: card for card in provider.fetch(Topic.SECTOR, SAMSUNG, make_ctx()).cards}
    assert cards["sector:customs:854232:exp"].value == 100.0


def test_memory_exports_add_dram_modules_from_the_six_digit_parent():
    web = FakeMonthly(customs={
        "854232": [("2026.10", "8542321010", 179.59e8, 1, 0, 0), ("2026.10", "8542329000", 163.67e8, 1, 0, 0),
                   ("2025.10", "854232", 88.87e8, 1, 0, 0)],
        # 847330 also holds CPUs, boards and cases: only the module line counts.
        "847330": [("2026.10", "8473304060", 158.13e8, 1, 0, 0), ("2026.10", "8473301000", 99e8, 1, 0, 0),
                   ("2025.10", "8473304060", 20.02e8, 1, 0, 0), ("2025.10", "8473309000", 50e8, 1, 0, 0)],
    })
    profiles = Profiles({"005930": StockProfile(code="005930", customs=[MEMORY_WITH_MODULES])})
    result = SectorProvider(profiles, "", http_get=web, customs_key="k").fetch(Topic.SECTOR, SAMSUNG, make_ctx())
    cards = {card.metric: card for card in result.cards}
    total = cards["sector:customs:854232+8473304060:exp"]
    assert round(total.value, 2) == 501.39 and total.as_of == "2026-10"
    assert round(cards["sector:customs:854232+8473304060:exp_yoy"].value, 1) == 360.5
    assert {params["hsSgn"] for url, params in web.calls if url == CUSTOMS_URL} == {"854232", "847330"}


def test_monthly_crude_unit_price_sums_sub_codes():
    provider = SectorProvider(monthly_profiles(), "", http_get=FakeMonthly(**MONTHLY_WEB), customs_key="k")
    cards = {card.metric: card for card in provider.fetch(Topic.SECTOR, S_OIL, make_ctx()).cards}
    price = cards["sector:customs:2709:imp_unit"]
    assert round(price.value, 4) == round(5e9 / (7e9 / 1000 * 7.33), 4) and price.unit == "USD_PER_BBL"
    previous = 5e9 / (7e9 / 1000 * 7.33)
    assert round(cards["sector:customs:2709:imp_unit_change"].value, 6) == round((price.value / previous - 1) * 100, 6)
    assert format_value(cards["sector:customs:2709:imp_volume"]) == "700.0만 톤"


def test_monthly_cards_are_new_only_on_the_day_a_newer_month_appears():
    state = {}
    web = FakeMonthly(**MONTHLY_WEB)
    first = SectorProvider(monthly_profiles(), "", http_get=web, customs_key="k").fetch(Topic.SECTOR, SAMSUNG, make_ctx(state))
    assert not any(card.is_new for card in first.cards)  # first look: a baseline, not a change
    state[SEEN_KEY]["customs:854232"] = {"month": "2026-10", "first_seen": "2026-11-16"}
    second = SectorProvider(monthly_profiles(), "", http_get=web, customs_key="k").fetch(Topic.SECTOR, SAMSUNG, make_ctx(state))
    export = next(card for card in second.cards if card.metric == "sector:customs:854232:exp")
    assert export.is_new and export.published_at == TRADE_DATE.isoformat() and "새 달" in export.note
    assert state[SEEN_KEY]["customs:854232"]["month"] == "2026-11"
    later = make_ctx(state)
    later.trade_date = date(2026, 12, 9)
    third = SectorProvider(monthly_profiles(), "", http_get=web, customs_key="k").fetch(Topic.SECTOR, SAMSUNG, later)
    assert not any(card.is_new for card in third.cards if card.source == "관세청 수출입실적")


def test_monthly_stats_without_keys_or_with_errors_say_why():
    no_keys = SectorProvider(monthly_profiles(), "", http_get=FakeMonthly(**MONTHLY_WEB)).fetch(Topic.SECTOR, SAMSUNG, make_ctx())
    assert no_keys.status == DataStatus.NO_PERMISSION
    assert "DATA_GO_KR_KEY" in no_keys.detail and "KOSIS_API_KEY" in no_keys.detail and "키 없음" in no_keys.detail
    # One key present, the other missing: still OK, but the missing part is named.
    half = SectorProvider(monthly_profiles(), "", http_get=FakeMonthly(**MONTHLY_WEB), customs_key="k").fetch(
        Topic.SECTOR, SAMSUNG, make_ctx())
    assert half.status == DataStatus.OK and half.detail == "KOSIS: 키 없음(KOSIS_API_KEY)"

    class Broken(FakeMonthly):
        def __call__(self, url, params=None, timeout=None):
            if url == CUSTOMS_URL:
                return FakeResponse(content=customs_xml([], code="30"))
            return FakeResponse(payload={"err": "20", "errMsg": "필수요청변수값이 누락되었습니다."})

    broken = SectorProvider(monthly_profiles(), "", http_get=Broken(), customs_key="k", kosis_key="k")
    result = broken.fetch(Topic.SECTOR, SAMSUNG, make_ctx())
    assert result.status == DataStatus.FETCH_FAILED and "키 거부" in result.detail and "오류 20" in result.detail


def test_tracking_box_shows_month_release_date_and_new_flag():
    from src.change_report.stocknote.note import _tracking
    from src.change_report.stocknote.render import _tracking_box

    card = EvidenceCard(security=SAMSUNG.key, topic="sector", metric="sector:x", label="반도체 생산지수(최근 월)",
                        as_of="2026-10", source="KOSIS", value=180.0, unit="INDEX", category="월간 통계",
                        published_at="2026-11-30", is_new=True, card_id="E9")
    box = _tracking_box(_tracking([card], load_registry(), Profiles({}), SAMSUNG.code))
    assert "2026-10월분 · 공표 2026-11-30" in box and "새 달" in box and "180.0" in box
    customs = EvidenceCard(security=SAMSUNG.key, topic="sector", metric="sector:y", label="메모리 수출액(최근 월)",
                           as_of="2026-10", source="관세청 수출입실적", value=343.0, unit="USD_100M", category="월간 통계",
                           published_at="2026-12-09", published_precision="first_seen", is_new=False, card_id="E10")
    box = _tracking_box(_tracking([customs], load_registry(), Profiles({}), SAMSUNG.code, "KOSIS: 키 없음(KOSIS_API_KEY)"))
    assert "멀린 처음 확인 2026-12-09" in box and "공표" not in box and "자료 빠짐: KOSIS: 키 없음" in box
    assert "멀린 처음 확인 2026-12-09" in format_evidence_line(customs) and "공표일" not in format_evidence_line(customs).replace("공표 날짜 미제공", "")


def test_profile_wires_monthly_sources_to_the_right_stocks():
    profiles = load_profiles()
    assert profiles.get("005930").customs[0]["hs"] == ["854232", "8473304060"] and profiles.get("000660").kosis
    assert all(item.get("unit_price") for item in profiles.get("010950").customs)
    assert profiles.get("078930").customs and profiles.get("012450").kosis
    registry = load_registry()
    for source in ("관세청 수출입실적", "KOSIS"):
        assert is_allowed(source, registry)
        assert {"fetch_allowed", "llm_processing_allowed", "external_transfer_allowed", "storage_allowed",
                "derivative_storage_allowed", "private_distribution_allowed", "retention_days", "terms_url",
                "verified_at"} <= set(registry["sources"][source] if "sources" in registry else registry[source])


def corp_zip(entries):
    rows = "".join(
        f"<list><corp_code>{code}</corp_code><corp_name>{name}</corp_name><stock_code>{stock}</stock_code>"
        f"<modify_date>20260101</modify_date></list>" for code, name, stock in entries
    )
    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CORPCODE.xml", f"<result>{rows}</result>")
    return buffer.getvalue()


def test_dart_shows_related_company_filings_under_the_stock():
    lists = {
        "00000001": {"status": "013"},
        "00000002": {"status": "000", "list": [
            {"rcept_no": "20261208000009", "report_nm": "단일판매ㆍ공급계약체결", "rcept_dt": "20261208", "flr_nm": "지에스칼텍스"},
        ]},
    }
    zipped = corp_zip([("00000001", "GS", "078930"), ("00000002", "지에스칼텍스", "")])

    def get(url, params=None, timeout=None):
        if url.endswith("corpCode.xml"):
            return FakeResponse(content=zipped)
        return FakeResponse(payload=lists[params["corp_code"]])

    provider = DartProvider("key", http_get=get, related={"078930": [["GS칼텍스", "지에스칼텍스"], ["없는회사"]]})
    result = provider.fetch(Topic.DISCLOSURE, GS, make_ctx({"watch_codes": ["078930"]}))
    assert result.status == DataStatus.OK and len(result.cards) == 1
    card = result.cards[0]
    assert card.label.startswith("GS칼텍스(관련회사)") and card.security == GS.key
    assert card.category == "공급계약" and not card.important  # never a big event on its own
    assert "관련회사 이름 확인 필요: 없는회사" in result.detail


def test_news_keywords_tie_articles_to_a_stock():
    rss = RSS.replace("연예 소식", "정제마진 반등")
    web = FakeWeb({"https://news.test/robots.txt": "", "https://news.test/rss": rss})
    desk = note_news.NewsDesk(news_registry(body="금지"), None, http_get=web, keywords={"S-Oil": ["정제마진"]})
    result = desk.collect(datetime(2026, 12, 7, 15, 30, tzinfo=KST), datetime(2026, 12, 8, 19, 40, tzinfo=KST),
                          ["삼성전자", "S-Oil"])
    item = next(item for item in result["items"] if item["title"] == "정제마진 반등")
    assert item["stocks"] == ["S-Oil"]
    assert load_profiles().keywords_for([GS])["GS"]


def test_note_shows_special_tracking_box(tmp_path):
    note = note_for(tmp_path)
    tracking = note["stocks"][0]["tracking"]
    assert tracking["untracked"] and all("reason" in item for item in tracking["untracked"])
    html_text = render_html(note)
    assert "특별 추적" in html_text and "미추적" in html_text


def test_registry_keeps_permission_records():
    fields = ("fetch_allowed", "llm_processing_allowed", "external_transfer_allowed", "storage_allowed",
              "derivative_storage_allowed", "private_distribution_allowed", "retention_days", "terms_url",
              "verified_at")
    registry = load_registry()
    for name, entry in registry.items():
        assert all(field in entry for field in fields), name
    assert is_allowed("미국 EIA", registry) and not is_allowed("TrendForce", registry)
    assert not is_allowed("정책브리핑 RSS", registry)


# -- forecast ledger --------------------------------------------------------------------
def ohlc_frame(last_day, rows=40, start_price=100.0, step=1.0):
    days = pd.bdate_range(end=last_day, periods=rows)
    opens = [start_price + step * i for i in range(rows)]
    return pd.DataFrame({"Open": opens, "Close": [value + step for value in opens], "Volume": [1000.0] * rows}, index=days)


def ledger_run(tmp_path, monkeypatch, day, frames, broadcast=None, force=False, hour=18):
    """A real run whose price tables (normally kept by the price provider) are the given ones."""
    def with_frames(spec, ctx):
        ctx.state["_frames"] = {key: frame[frame.index <= pd.Timestamp(ctx.trade_date)] for key, frame in frames.items()}
        return collect(spec, ctx)

    monkeypatch.setattr(runner, "collect", with_frames)
    monkeypatch.setattr(note_publish, "html_to_pdf", lambda *args, **kwargs: None)
    settings = Settings(data_dir=tmp_path, telegram_bot_token="t", telegram_chat_id="42", joker_backend="off",
                        hermes_enabled=False, gemini_api_key="k" if broadcast else "")
    if broadcast:
        desk = type("Desk", (), {"run": lambda self, trade_date, now, securities, news=None: broadcast})()
        monkeypatch.setattr(runner, "build_broadcast_desk", lambda settings, llm, ledger, dry_run=False: desk)
    return run_once(tmp_path, RecordingPost(), now=datetime(2026, 12, day, hour, 5, tzinfo=KST), force=force,
                    settings=settings)


def test_ledger_gives_each_verdict_an_id_and_scores_it_once_in_its_own_record(tmp_path, monkeypatch):
    # Stock climbs 1 a day from 100, the index 1 a day from 1000: the stock wins every window.
    frames = {"KR:005930": ohlc_frame("2026-12-31", rows=60), "KR:MARKET": ohlc_frame("2026-12-31", rows=60, start_price=1000.0)}
    assert market_key("KR") == "KR:MARKET"
    ledger_run(tmp_path, monkeypatch, 8, frames)
    store = Store(tmp_path)
    records = list(store.iter_records())
    assert [record["type"] for record in records] == ["verdict", "decision_lock", "price_snapshot", "delivery"]
    verdict = records[0]
    assert verdict["forecast_id"] == "MV-KR-2026-12-08-005930" and verdict["rerun_of"] == ""
    assert len(records[1]["lock_hash"]) == 64 and records[1]["lock_hash"] != records[1]["hash"]
    before = json.dumps(verdict, sort_keys=True)

    # A forced second run of the same day is a separate forecast that points at the first.
    ledger_run(tmp_path, monkeypatch, 8, frames, force=True, hour=19)
    rerun = [record for record in store.iter_records() if record["type"] == "verdict"][1]
    assert rerun["forecast_id"].startswith("MV-KR-2026-12-08-005930-r") and rerun["rerun_of"] == verdict["forecast_id"]
    assert [record["type"] for record in store.iter_records()].count("price_snapshot") == 1  # same rows: one snapshot

    # Dec 9..15 are the five sessions. On Dec 14 the window is still open: nothing is scored.
    ledger_run(tmp_path, monkeypatch, 14, frames)
    assert not [record for record in store.iter_records() if record["type"] == "outcome"]
    ledger_run(tmp_path, monkeypatch, 15, frames)
    outcomes = [record for record in store.iter_records() if record["type"] == "outcome"]
    assert {(o["forecast_id"], o["horizon_sessions"]) for o in outcomes} == {
        (verdict["forecast_id"], 5), (rerun["forecast_id"], 5)}
    first = next(o for o in outcomes if o["forecast_id"] == verdict["forecast_id"])
    start_open = float(frames["KR:005930"].loc["2026-12-09", "Open"])
    assert first["status"] == "scored" and first["start_session"] == "2026-12-09" and first["end_session"] == "2026-12-15"
    assert first["prices"]["stock_open"] == start_open and first["prices"]["stock_close"] == start_open + 5.0
    assert first["beat_index"] is True and first["predicted"]["verdict"] == "상승" and first["scored_on"] == "2026-12-15"
    # The score can be recomputed from the saved file named by its hash.
    snapshot = [record for record in store.iter_records() if record["type"] == "price_snapshot"][-1]
    assert snapshot["files"]["KR:005930"]["sha256"] == first["price_files"]["stock"]
    saved = pd.read_csv(tmp_path / snapshot["files"]["KR:005930"]["file"], index_col="Date", parse_dates=True)
    assert saved.index[-1] == pd.Timestamp("2026-12-15")  # nothing after the report's trade date is on file
    index_saved = pd.read_csv(tmp_path / snapshot["files"]["KR:MARKET"]["file"], index_col="Date", parse_dates=True)
    again = scoring.score_window(saved, index_saved, date(2026, 12, 9), 5)
    assert again["stock_return_pct"] == pytest.approx(first["stock_return_pct"])

    # Another run adds no second outcome, and the original verdict line is untouched.
    ledger_run(tmp_path, monkeypatch, 16, frames)
    assert len([record for record in store.iter_records() if record["type"] == "outcome"]) == 2
    assert json.dumps(next(store.iter_records()), sort_keys=True) == before
    assert store.verify_chain() == (True, []) and forecast_ledger.verify_prices(store) == []
    path = tmp_path / snapshot["files"]["KR:005930"]["file"]
    path.write_text(path.read_text().replace("105", "999", 1))
    assert any("price file changed" in problem for problem in forecast_ledger.verify_prices(store))


def test_ledger_never_scores_with_rows_later_than_the_trade_date():
    store_frames = {"KR:005930": ohlc_frame("2026-12-31", rows=60), "KR:MARKET": ohlc_frame("2026-12-31", rows=60, start_price=1000.0)}

    class OneForecast:
        forecasts = {"MV-KR-2026-12-08-005930": {
            "forecast_type": "verdict", "security": "KR:005930", "name": "삼성전자", "trade_date": "2026-12-08",
            "start_session": "2026-12-09", "scored": True, "new_sample": True, "rerun_of": "", "predicted": {}}}
        done = set()

    # The tables hold rows to Dec 31, but as of Dec 14 only four sessions of the window exist.
    assert forecast_ledger.due_outcomes(OneForecast(), "KR", date(2026, 12, 14), dict(store_frames), None) == []
    due = forecast_ledger.due_outcomes(OneForecast(), "KR", date(2026, 12, 15), dict(store_frames), None)
    assert [(o["horizon_sessions"], o["end_session"]) for o in due] == [(5, "2026-12-15")]
    # A halted day on the stock side is written down once as unscorable instead of waiting for ever.
    halted = dict(store_frames, **{"KR:005930": store_frames["KR:005930"].drop(pd.Timestamp("2026-12-11"))})
    due = forecast_ledger.due_outcomes(OneForecast(), "KR", date(2026, 12, 15), halted, None)
    assert [(o["status"], o["reason"]) for o in due] == [("unscorable", "sessions do not line up or a price is empty")]


def test_ledger_logs_broadcast_picks_once_and_scores_only_real_forecasts(tmp_path, monkeypatch):
    def pick(name, code, tone, speaker="박 위원", kind="stock", video="vid1"):
        return {"name": name, "code": code, "kind": kind, "speaker": speaker, "claim": "오른다", "basis": "수주 3조",
                "condition": "환율 안정 시" if tone == "조건부" else "", "horizon": "내년 상반기", "tone": tone,
                "has_numbers": True, "time": "12:30", "program": "방송 A", "affiliation": "가나증권",
                "video_id": video, "link": f"https://www.youtube.com/watch?v={video}&t=750s"}

    def digest(day, picks):
        return {"status": "ok", "date": f"2026-12-{day:02d}", "notes": [], "overview": {"common": [], "split": [], "numbers": []},
                "holdings": {}, "picks": {"today": picks, "repeated": [], "warnings": []}, "programs": []}

    frames = {"KR:005930": ohlc_frame("2026-12-31", rows=60), "KR:MARKET": ohlc_frame("2026-12-31", rows=60, start_price=1000.0)}
    today = [pick("한화오션", "042660", "단정"), pick("두산", "000150", "조건부"), pick("LG", "003550", "관심"),
             pick("조선", "", "단정", kind="sector"), pick("이름만", "", "단정")]
    ledger_run(tmp_path, monkeypatch, 8, frames, broadcast=digest(8, today))
    ledger_run(tmp_path, monkeypatch, 8, frames, broadcast=digest(8, today), force=True, hour=19)  # re-run: no doubles
    store = Store(tmp_path)
    picks = {record["name"]: record for record in store.iter_records() if record["type"] == "broadcast_pick"}
    assert len(picks) == 5 and len([r for r in store.iter_records() if r["type"] == "broadcast_pick"]) == 5
    ocean = picks["한화오션"]
    assert ocean["forecast_id"].startswith("BP-KR-2026-12-08-vid1-") and ocean["claim_type"] == "forecast"
    assert ocean["basis"] == "수주 3조" and ocean["video_time"] == "12:30" and ocean["horizon_text"] == "내년 상반기"
    assert ocean["scoring"]["scored"] and ocean["scoring"]["start_session"] == "2026-12-09"
    assert picks["두산"]["claim_type"] == "conditional" and picks["두산"]["condition_known"] is True
    assert [picks[name]["scoring"]["why_not"] for name in ("LG", "조선", "이름만")] == [
        "mention only", "sector pick", "no stock code"]
    types = [record["type"] for record in store.iter_records()]
    assert types.index("broadcast_pick") > types.index("decision_lock")  # after the verdicts are locked

    # The same speaker repeats the stock next day: kept, but not a new sample. Another speaker is.
    ledger_run(tmp_path, monkeypatch, 9, frames, broadcast=digest(9, [
        pick("한화오션", "042660", "단정", video="vid2"), pick("한화오션", "042660", "단정", speaker="최 대표", video="vid2")]))
    later = [r for r in store.iter_records() if r["type"] == "broadcast_pick" and r["trade_date"] == "2026-12-09"]
    assert [(r["independent_sample"], r["episode_id"] == ocean["forecast_id"]) for r in later] == [(False, True), (True, False)]

    # Scoring a pick reads that stock's prices only when its window is complete, and keeps the rows read.
    asked = []

    def reader(symbol, start, end):
        asked.append((symbol, end))
        return ohlc_frame("2026-12-31", rows=60, start_price=50.0, step=-0.1)

    book = forecast_ledger.Book(store)
    assert forecast_ledger.update(book, "KR", date(2026, 12, 14), date(2026, 12, 15), "r", "t", frames, {}, reader)["outcomes"] == 0
    assert asked == []
    done = forecast_ledger.update(book, "KR", date(2026, 12, 15), date(2026, 12, 16), "r", "t", frames, {}, reader)
    outcomes = [r for r in store.iter_records() if r["type"] == "outcome" and r["forecast_type"] == "broadcast_pick"]
    assert {o["name"] for o in outcomes} == {"한화오션", "두산"} and all(o["beat_index"] is False for o in outcomes)
    assert done["outcomes"] == len(outcomes) + 2  # plus the two verdicts of Dec 8
    assert all(o["price_files"]["stock"] for o in outcomes) and forecast_ledger.verify_prices(store) == []
    assert store.verify_chain() == (True, [])


# -- short edition of the note ----------------------------------------------------------------
def _digest_note():
    card = lambda cid, label, value: {"id": cid, "label": label, "value": value}
    claims = [{"speaker": "이경민", "claim": "4,900선을 지키면 반등", "basis": "수출 물량", "condition": "", "time": "7:50", "link": "https://yt.test/a"}]
    other = [{"speaker": "이권희", "claim": "하단은 4,600선", "basis": "옵션", "condition": "", "time": "22:19", "link": "https://yt.test/b"}]
    return {
        "trade_date": "2026-12-11", "market": {"cards": [card("E1", "코스피 정규장 종가", "5,064.32")]},
        "news": {"items": [{"title": "반도체 수출 244% 급증", "summary": ["12월 초 243.8% 늘었다."], "outlet": "연합뉴스", "url": "https://n.test/1"}]},
        "stocks": [{"name": "삼성전자", "code": "005930", "tracking": {"cards": []},
                    "cards": [card("E2", "삼성전자 종가(KRX+NXT 통합)", "179,500원"), card("E3", "수출액", "569.6억 달러"), card("E4", "정정 내용", "긴 글")],
                    "changes": [{"text": "코스피는 5,064.32[E1]입니다."}, {"text": "종가는 179,500원[E2]입니다."}, {"text": "수출액은 569.6억 달러[E3]입니다."},
                                {"text": "정정 공시 원문 44,600 65,200 (단위 : 백만 원) " + "가" * 200 + "[E4]"}],
                    "hypotheses": [{"text": "가설입니다. 업황 덕일 수 있습니다."}], "risks": [{"text": "재고가 늘었습니다."}], "counterpoints": [], "invalidation": [{"text": "흐름이 바뀌면 버립니다."}]}],
        "broadcast": {"holdings": {}, "picks": {"today": []}, "programs": [
            {"program": "하나", "outlook": ["하나 전망"], "claims": claims, "charts": []}, {"program": "둘", "outlook": ["둘 전망"], "claims": other, "charts": []}]},
    }


class _DigestLLM:
    def __init__(self, stock, video):
        self.answers = {"digest_stock": stock, "digest_video": video}

    def complete_json(self, *, role, model, system, user, schema):
        answer = self.answers[role]
        if answer is None:
            raise LLMError("down")
        return LLMResult(data=answer, model=model)


def test_digest_keeps_locked_sentences_and_drops_references_with_unknown_numbers():
    from src.change_report.stocknote import digest

    note = _digest_note()
    before = json.dumps(note, ensure_ascii=False)
    ref = lambda sentence, material, line: {"sentence": sentence, "material": material, "stance": "배경", "line": line}
    stock = {"keep": ["S1", "S2", "S3"], "short": [{"sentence": "S2", "text": "거래금액을 44,600백만 원에서 65,200백만 원으로 올렸습니다[E4]."}],
             "evidence": [ref("S1", "M1", "12월 초에도 243.8% 늘었습니다."), ref("S1", "M2", "999% 늘었습니다."), ref("S3", "M9", "없는 자료")]}
    views = [{"point": "V1", "answer": "4,900선"}, {"point": "V2", "answer": "4,600선"}]
    video = {"programs": [{"program": "하나", "headline": "8,000선 간다", "points": ["V2", "V1"]}],
             "topics": [{"question": "어디까지 내릴까", "views": views}, {"question": "한 방송만 답함", "views": views[:1]}]}
    out = digest.build(note, _DigestLLM(stock, video), "m")
    parts = out["stocks"]["005930"]
    # Sentences that only repeat page 1 or the price header are left out; the filing excerpt becomes one line.
    assert [row["text"] for row in parts["changes"]] == ["수출액은 569.6억 달러[E3]입니다.", "거래금액을 446억 원에서 652억 원으로 올렸습니다[E4]."]
    assert [row["line"] for row in parts["changes"][0]["evidence"]] == ["12월 초에도 243.8% 늘었습니다."]
    assert parts["hypotheses"][0] == {"text": "업황 덕일 수 있습니다.", "evidence": []}
    assert parts["risks"] and parts["invalidation"]  # never silently missing
    assert out["youtube"]["programs"][0]["headline"] == "하나 전망"  # 8,000 is not in the source
    assert [p["speaker"] for p in out["youtube"]["programs"][0]["points"]] == ["이경민"]
    assert [t["question"] for t in out["youtube"]["topics"]] == ["어디까지 내릴까"]
    assert json.dumps(note, ensure_ascii=False) == before
    down = digest.build(note, _DigestLLM(None, None), "m")
    assert down["stocks"]["005930"]["risks"] and down["youtube"]["programs"][1]["headline"] == "둘 전망" and not down["youtube"]["topics"]


def test_picks_are_ordered_by_how_well_they_check_out():
    from src.change_report.stocknote.digest import rank_picks

    pick = lambda name, verdict, numbers=False, program="하나", condition="조건": {
        "name": name, "code": "", "program": program, "has_numbers": numbers, "condition": condition, "check": {"verdict": verdict}}
    picks = [pick("가", "반대 자료 있음", True), pick("나", "일부 맞음"), pick("다", "일부 맞음", True), pick("라", "근거 맞음"), pick("마", "일부 맞음", program="둘"), pick("마", "일부 맞음")]
    assert [picks[row["pick"]]["name"] for row in rank_picks(picks)] == ["라", "다", "마", "마", "나", "가"]
