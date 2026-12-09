#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Make sample 주식노트 files from MADE-UP data (no network, no AI, nothing sent).

Three kinds of days go through the real pipeline (collect -> rules -> note ->
HTML -> PDF) so the layout, length and depth of explanation can be judged
before real data is connected. Every page is stamped as a sample.

    python scripts/stocknote_sample.py --out /tmp/stocknote-samples
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

from src.change_report import runner  # noqa: E402
from src.change_report.llm import LLMResult  # noqa: E402
from src.change_report.markets import MarketSpec  # noqa: E402
from src.change_report.models import DataStatus, EvidenceCard, FetchResult, Security, Topic, market_key  # noqa: E402
from src.change_report.providers.base import Provider  # noqa: E402
from src.change_report.providers.kr_price import KOSPI, FdrPriceProvider  # noqa: E402
from src.change_report.settings import Settings, parse_watchlist, DEFAULT_KR_WATCHLIST  # noqa: E402
from src.change_report.stocknote.pdf import html_to_pdf  # noqa: E402
from src.change_report.stocknote.render import render_html  # noqa: E402
from src.change_report.telegram import TelegramSender  # noqa: E402

SAMPLE_NOTICE = "견본 · 가짜 자료로 만든 양식 확인용입니다. 실제 시세·공시가 아닙니다."
BASE_PRICE = {"005930": 71000, "000660": 182000, "078930": 43500, "010950": 61200, "012450": 318000, KOSPI[0]: 2710}
_OUTLOOK = {"상승": "높음", "하락": "낮음", "중립": "비슷함", "보류": "판단 보류"}


def _frame(symbol: str, end: date, last_change: float, volume_ratio: float = 1.0, drift: float = 0.0,
           swing: float = 1.2) -> pd.DataFrame:
    """A made-up price history whose last day moves by ``last_change`` percent."""
    rng = random.Random(f"{symbol}|{end.isoformat()}")
    days = pd.bdate_range(end=end.isoformat(), periods=90)
    close = float(BASE_PRICE[symbol])
    closes, volumes = [], []
    for _ in days[:-1]:
        close *= 1 + (drift + rng.uniform(-swing, swing)) / 100
        closes.append(round(close, 2))
        volumes.append(float(int(1_000_000 * rng.uniform(0.8, 1.2))))
    closes.append(round(closes[-1] * (1 + last_change / 100), 2))
    volumes.append(float(int(1_000_000 * volume_ratio)))
    return pd.DataFrame({"Close": closes, "Volume": volumes}, index=days)


class _Static(Provider):
    def __init__(self, name: str, answers: Dict[Topic, Callable[..., FetchResult]]):
        self.name, self._answers = name, answers

    def supports(self, topic: Topic) -> bool:
        return topic in self._answers

    def fetch(self, topic, security, ctx):
        return self._answers[topic](self, topic, security, ctx)


def _none(provider, topic, security, ctx):
    return FetchResult(topic=topic.value, status=DataStatus.NO_EVENT, provider=provider.name)


def _failed(detail: str):
    def answer(provider, topic, security, ctx):
        return FetchResult(topic=topic.value, status=DataStatus.FETCH_FAILED, provider=provider.name, detail=detail)
    return answer


def _filings(titles: Dict[str, str]):
    def answer(provider, topic, security, ctx):
        title = titles.get(security.code)
        if not title:
            return _none(provider, topic, security, ctx)
        card = EvidenceCard(
            security=security.key, topic=topic.value, metric="filing:sample", label="새 공시", unit="EVENT",
            kind="event", text=title, as_of=ctx.trade_date.isoformat(), source=provider.name, important=True,
            source_url="https://dart.fss.or.kr/", published_at=f"{ctx.trade_date.isoformat()} 14:10",
            published_precision="time",
        )
        return FetchResult(topic=topic.value, status=DataStatus.OK, provider=provider.name, cards=[card])
    return answer


def _macro(usd: float, usd_change: float, ktb: float, ktb_change: float):
    def answer(provider, topic, security, ctx):
        common = dict(security=market_key(ctx.market), topic=topic.value, source=provider.name,
                      as_of=ctx.trade_date.isoformat(), source_url="https://ecos.bok.or.kr/")
        cards = [
            EvidenceCard(metric="usdkrw", label="원/달러 환율(매매기준율)", value=usd, unit="KRW_PER_USD", **common),
            EvidenceCard(metric="usdkrw_change", label="원/달러 환율 전일 대비 변화", value=usd_change,
                         unit="KRW_PER_USD", signed=True, kind="derived", **common),
            EvidenceCard(metric="base_rate", label="한국은행 기준금리", value=2.5, unit="PCT", **common),
            EvidenceCard(metric="ktb_3y", label="국고채 3년 금리", value=ktb, unit="PCT", **common),
            EvidenceCard(metric="ktb_3y_change", label="국고채 3년 금리 전일 대비 변화", value=ktb_change,
                         unit="PCT_POINT", signed=True, kind="derived", **common),
        ]
        return FetchResult(topic=topic.value, status=DataStatus.OK, provider=provider.name, cards=cards)
    return answer


_KEYS = (
    ("전일 대비 등락률", "chg"), ("최근 20거래일 수익률", "r20"), ("거래량(최근", "vol"), ("직전 거래일 종가", "prev"),
    ("정규장 종가", "close"), ("종가(KRX+NXT 통합)", "close"), ("새 공시", "ev"), ("환율 전일 대비", "usdchg"), ("원/달러 환율", "usd"),
    ("금리 전일 대비", "ktbchg"), ("국고채", "ktb"), ("기준금리", "base"),
)


def _card_keys(table: str, prefix: str = "") -> Dict[str, str]:
    found: Dict[str, str] = {}
    for line in table.splitlines():
        match = re.match(r"(E\d+) \| ([^|]+) \|", line)
        if not match:
            continue
        for needle, key in _KEYS:
            if needle in match.group(2):
                found.setdefault(prefix + key, match.group(1))
                break
    return found


class SampleLLM:
    """Stands in for Claude: picks cards by name and writes fixed sentences without digits."""

    def __init__(self, scripts: Dict[str, Dict[str, Any]]):
        self.scripts = scripts

    def complete_json(self, *, role, model, system, user, schema):
        name = re.search(r"종목: (.+?) \(", user).group(1)
        stock_part, _, market_part = user.partition("[시장 공통 카드]")
        keys = {**_card_keys(stock_part), **_card_keys(market_part, "m.")}
        script = self.scripts[name]

        def statement(text: str) -> Dict[str, Any]:
            used = re.findall(r"<([a-z0-9.]+)>", text)
            rendered = re.sub(r"<([a-z0-9.]+)>", lambda m: "{" + keys[m.group(1)] + "}", text)
            return {"text": rendered, "claims": [{"card": keys[key], "direction": "none"} for key in used]}

        data = {
            "changes": [statement(text) for text in script.get("changes", [])],
            "hypotheses": [statement(text) for text in script.get("hypotheses", [])],
            "risks": [statement(text) for text in script.get("risks", [])],
            "invalidation": [statement(text) for text in script.get("invalidation", [])],
            "outlook_5d": _OUTLOOK[script["verdict"]],
            "outlook_20d": _OUTLOOK[script["verdict"]],
            "confidence": script.get("confidence", "보통"),
            "key_cards": [keys[key] for key in script.get("key", [])],
        }
        return LLMResult(data=data, model=model, usage={"input_tokens": 0, "output_tokens": 0})


def _issue(code: str, verdict: str, issued: str, expires: str) -> Dict[str, Any]:
    return {"issue_id": f"KR:{code}|{issued}", "issued_on": issued, "expires_on": expires, "verdict": verdict,
            "confidence": "보통", "outlook_5d": _OUTLOOK[verdict], "outlook_20d": _OUTLOOK[verdict]}


SCENARIOS: Dict[str, Dict[str, Any]] = {
    "1-평범한-날": {
        "day": date(2026, 12, 8),
        "news": True,
        "moves": {KOSPI[0]: 0.4, "005930": 0.6, "000660": -0.8, "078930": 0.2, "010950": 2.4, "012450": -0.3},
        "volume": {"010950": 2.6},
        "macro": (1392.5, -2.1, 2.61, -0.01),
        "filings": {},
        "issues": {
            "KR:005930": _issue("005930", "중립", "2026-12-03", "2026-12-31"),
            "KR:000660": _issue("000660", "상승", "2026-12-01", "2026-12-29"),
            "KR:078930": _issue("078930", "중립", "2026-12-04", "2027-01-04"),
            "KR:012450": _issue("012450", "상승", "2026-11-27", "2026-12-24"),
        },
        "scripts": {
            "S-Oil": {
                "verdict": "중립", "confidence": "낮음",
                "changes": ["종가는 <close>로 전일 대비 <chg> 움직였습니다.",
                            "거래량은 최근 평소 수준의 <vol>로 늘었습니다."],
                "hypotheses": ["새 공시 없이 가격과 거래량이 함께 움직여, 원인은 확인되지 않았습니다. 같은 날 코스피는 <m.chg> 움직였습니다."],
                "risks": ["최근 한 달 수익률은 <r20>로, 하루 움직임만으로 흐름이 바뀌었다고 보기 어렵습니다."],
                "invalidation": ["전일 대비 등락률(<chg>)이 며칠 안에 모두 되돌려지면 이 관찰을 버립니다."],
            },
        },
    },
    "2-급락과-중요-공시": {
        "day": date(2026, 12, 10),
        "moves": {KOSPI[0]: -3.2, "005930": -5.1, "000660": -7.4, "078930": -1.9, "010950": -2.6, "012450": 8.3},
        "volume": {"005930": 2.9, "000660": 3.6, "012450": 4.2, "010950": 1.4, "078930": 1.3},
        "macro": (1418.0, 21.5, 2.74, 0.09),
        "filings": {"012450": "단일판매ㆍ공급계약체결", "000660": "[기재정정]신규시설투자등"},
        "issues": {
            "KR:078930": _issue("078930", "중립", "2026-12-04", "2027-01-04"),
        },
        "scripts": {
            "삼성전자": {
                "verdict": "중립", "confidence": "낮음",
                "changes": ["종가는 <close>로 전일 대비 <chg> 내렸고, 코스피도 <m.chg> 내렸습니다.",
                            "거래량은 평소의 <vol>였습니다.",
                            "원/달러 환율은 <m.usd>로 전일 대비 <m.usdchg> 올랐습니다."],
                "hypotheses": ["오늘은 네 마녀의 날이라 만기 관련 주문이 낙폭을 키웠을 수 있습니다. 다만 이를 직접 보여 주는 수급 카드는 없어 원인은 확인되지 않았습니다. 코스피는 <m.chg> 움직였습니다.",
                               "종가가 볼린저 밴드 아래 띠 근처까지 내려왔는지는 뒤쪽 깊이 보기의 그래프에서 확인할 수 있습니다. 띠 밖이라는 사실만으로 반등을 뜻하지는 않습니다. 전일 대비 <chg>입니다."],
                "risks": ["환율 상승(<m.usdchg>)이 이어지면 외국인 매도가 더 나올 수 있습니다."],
                "invalidation": ["등락률(<chg>)과 지수 등락률(<m.chg>)의 차이가 더 벌어지면 중립 판단을 다시 봅니다."],
            },
            "SK하이닉스": {
                "verdict": "하락", "confidence": "보통", "key": ["chg"],
                "changes": ["종가는 <close>로 전일 대비 <chg> 내려 지수(<m.chg>)보다 크게 빠졌습니다.",
                            "새 공시가 있습니다: <ev>", "거래량은 평소의 <vol>였습니다."],
                "hypotheses": ["정정공시는 제목만으로는 무엇이 바뀌었는지 알 수 없습니다. 투자 규모나 시기가 바뀌었다면 주가에 영향을 줄 수 있어 본문 확인이 필요합니다. <ev>"],
                "risks": ["정정 내용이 단순 기재 오류라면 오늘 낙폭(<chg>)은 과했을 수 있습니다."],
                "invalidation": ["정정공시(<ev>) 본문에서 투자 축소가 아닌 것으로 확인되면 이 판단을 버립니다."],
            },
            "S-Oil": {
                "verdict": "중립", "confidence": "낮음",
                "changes": ["종가는 <close>로 전일 대비 <chg> 내렸지만 지수(<m.chg>)보다는 덜 빠졌습니다."],
                "hypotheses": ["환율 상승(<m.usdchg>)은 원유를 달러로 사는 정유사에 비용 부담이 될 수 있습니다. 다만 유가 카드가 없어 판단 근거로 쓰지 않았습니다."],
                "invalidation": ["등락률(<chg>)이 지수보다 계속 나쁘게 나오면 다시 봅니다."],
            },
            "한화에어로스페이스": {
                "verdict": "상승", "confidence": "보통", "key": ["ev", "chg"],
                "changes": ["새 공시가 있습니다: <ev>",
                            "지수가 <m.chg> 내린 날 종가는 <close>로 전일 대비 <chg> 올랐습니다.",
                            "거래량은 평소의 <vol>였습니다."],
                "hypotheses": ["공급계약 공시가 나온 날 거래량과 함께 올라, 시장이 계약을 호재로 받아들였을 가능성이 있습니다. 계약 금액과 기간은 제목에 없어 본문 확인 전에는 크기를 말할 수 없습니다. <ev>"],
                "risks": ["최근 한 달 수익률이 이미 <r20>여서, 좋은 소식이 주가에 먼저 반영되었을 수 있습니다."],
                "invalidation": ["오늘 오른 폭(<chg>)을 며칠 안에 모두 내주면 이 판단을 버립니다."],
            },
        },
    },
    "3-자료-일부-누락": {
        "day": date(2026, 12, 9),
        "moves": {KOSPI[0]: -0.5, "005930": -0.4, "000660": 1.1, "078930": 0.3, "010950": -0.9, "012450": 3.6},
        "volume": {"012450": 2.2},
        "macro": None,  # ECOS lookup fails
        "filings": {},
        "price_fail": {"078930", "010950"},
        "issues": {
            "KR:005930": _issue("005930", "중립", "2026-12-03", "2026-12-31"),
            "KR:000660": _issue("000660", "상승", "2026-12-01", "2026-12-29"),
            "KR:078930": _issue("078930", "중립", "2026-12-04", "2027-01-04"),
            "KR:012450": _issue("012450", "상승", "2026-11-27", "2026-12-24"),
        },
        "scripts": {
            "한화에어로스페이스": {
                "verdict": "상승", "confidence": "낮음", "key": ["chg"],
                "changes": ["종가는 <close>로 전일 대비 <chg> 올랐고 거래량은 평소의 <vol>였습니다."],
                "hypotheses": ["새 공시 없이 오른 날이라 원인은 확인되지 않았습니다. 코스피는 <m.chg> 움직였습니다."],
                "risks": ["금리·환율 자료를 오늘 받지 못해, 시장 전체 여건은 확인하지 못했습니다. 등락률 <chg> 기준의 관찰입니다."],
                "invalidation": ["등락률(<chg>)이 되돌려지면 이 판단을 버립니다."],
            },
        },
    },
}


def _news(day: date, title: str, outlet: str, hour: str, summary: List[str], stocks=(), category: str = "") -> Dict[str, Any]:
    item = {"outlet": outlet, "title": title, "url": "https://example.invalid/sample", "body_used": True,
            "published": f"{day.isoformat()}T{hour}+09:00", "summary": summary, "stocks": list(stocks)}
    if category:
        item["category"] = category
    return item


def sample_news(day: date) -> Dict[str, Any]:
    """Made-up articles (about a normal day's volume) to judge the news page layout."""
    items = [
        _news(day, "코스피, 외국인 매수에 사흘 만에 반등", "한국경제", "16:05",
              ["코스피가 외국인 순매수에 힘입어 사흘 만에 올랐습니다.", "반도체 대형주가 지수 상승을 이끌었습니다.",
               "기사에 인용된 증권사 연구원은 환율 안정이 외국인 매수에 도움이 됐다고 봤습니다."], category="시장·거시"),
        _news(day, "원·달러 환율, 미국 고용지표 앞두고 보합", "연합뉴스", "16:40",
              ["원·달러 환율이 큰 변화 없이 마감했습니다.", "시장은 이번 주 미국 고용지표를 기다리고 있습니다."], category="시장·거시"),
        _news(day, "한국은행 \"물가 둔화 흐름 이어져\"", "매일경제", "17:20",
              ["한국은행이 물가 상승세가 둔화하고 있다고 밝혔습니다.", "기준금리 방향에 대한 언급은 없었습니다."], category="시장·거시"),
        _news(day, "SK하이닉스, 차세대 HBM 공급 협상 막바지", "한국경제", "18:10",
              ["SK하이닉스가 차세대 HBM 공급 조건을 두고 고객사와 막바지 협상 중이라고 기사가 전했습니다.",
               "회사는 공식 확인을 하지 않았습니다.", "협상이 끝나면 내년 메모리 실적 전망에 영향을 줄 수 있다고 기사는 봤습니다."],
              stocks=["SK하이닉스"]),
        _news(day, "삼성전자, 파운드리 고객사 추가 확보 추진", "매일경제", "17:05",
              ["삼성전자가 파운드리 신규 고객 확보를 추진한다고 기사가 보도했습니다.", "구체적인 계약 내용은 나오지 않았습니다."],
              stocks=["삼성전자"]),
        _news(day, "D램 현물가격 3주째 상승", "연합뉴스", "16:55",
              ["D램 현물가격이 3주 연속 올랐다고 기사가 전했습니다.", "메모리 업체 실적 기대가 커지고 있습니다."],
              stocks=["삼성전자", "SK하이닉스"]),
        _news(day, "정제마진 반등에 정유주 강세", "한국경제", "16:30",
              ["아시아 정제마진이 반등하면서 정유주가 올랐습니다.", "기사는 겨울철 난방유 수요를 이유로 들었습니다."],
              stocks=["S-Oil", "GS"]),
        _news(day, "한화에어로스페이스, 루마니아 자주포 2차 계약 협의", "매일경제", "18:30",
              ["한화에어로스페이스가 루마니아와 자주포 추가 계약을 협의 중이라고 기사가 전했습니다.",
               "계약 규모는 공개되지 않았습니다."], stocks=["한화에어로스페이스"]),
        _news(day, "2차전지 소재주, 중국 증설 소식에 약세", "연합뉴스", "16:20",
              ["중국 업체의 소재 증설 소식에 국내 2차전지 소재주가 내렸습니다."], category="업종·산업"),
        _news(day, "금융위, 공매도 전산 시스템 점검 결과 발표", "한국경제", "17:45",
              ["금융위원회가 공매도 전산 시스템 점검 결과를 발표했습니다.", "위반 사례 처리 일정도 함께 밝혔습니다."],
              category="정책·규제"),
        _news(day, "정부, 반도체 세액공제 연장안 국회 제출", "매일경제", "18:50",
              ["정부가 반도체 시설투자 세액공제 연장안을 국회에 냈습니다.", "통과 여부는 이달 말 결정됩니다."],
              category="정책·규제"),
        _news(day, "엔비디아 실적 발표 앞두고 미국 반도체주 혼조", "연합뉴스", "07:10",
              ["미국 반도체주가 엔비디아 실적 발표를 앞두고 엇갈렸습니다.", "기사는 AI 서버 수요 전망이 관심사라고 전했습니다."],
              category="해외"),
        _news(day, "국제유가, 중동 긴장에 2% 상승", "한국경제", "07:30",
              ["국제유가가 중동 지역 긴장으로 올랐습니다."], category="해외"),
    ]
    return {"status": "ok", "items": items}


def build(name: str, scenario: Dict[str, Any], out_dir: Path) -> Dict[str, Any]:
    day: date = scenario["day"]
    failing = scenario.get("price_fail", set())

    def reader(symbol: str, start: str, end: str) -> pd.DataFrame:
        if symbol in failing:
            raise ConnectionError("sample outage")
        return _frame(symbol, day, scenario["moves"][symbol], scenario.get("volume", {}).get(symbol, 1.0))

    macro = scenario["macro"]
    providers: List[Provider] = [
        FdrPriceProvider(reader=reader),
        _Static("OpenDART", {Topic.DISCLOSURE: _filings(scenario["filings"])}),
        _Static("KRX KIND", {Topic.MARKET_ALERT: _none}),
        _Static("한국은행 ECOS", {Topic.MACRO: _macro(*macro) if macro else _failed("ConnectionError")}),
    ]
    spec = MarketSpec(
        code="KR", name="한국", timezone="Asia/Seoul", currency="KRW", calendar="XKRX", report_time="20:30",
        session_label="통합 시세 기준(KRX+NXT)", session_note="종목 종가·거래량은 KRX 정규장과 넥스트레이드(NXT, 20시 마감)를 합친 값입니다. 코스피는 KRX 지수입니다.",
        securities=[Security(market="KR", code=code, name=label) for code, label in parse_watchlist(DEFAULT_KR_WATCHLIST)],
        providers=providers,
    )
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "state.json").write_text(json.dumps({"issues": scenario["issues"]}, ensure_ascii=False), encoding="utf-8")
        settings = Settings(data_dir=Path(tmp), joker_backend="off", hermes_enabled=False,
                            claude_bin="sample-run-never-starts-claude")
        outcome = runner.run(
            "KR", now=datetime(day.year, day.month, day.day, 19, 40, tzinfo=spec.tz), dry_run=True,
            settings=settings, spec=spec, llm=SampleLLM(scenario["scripts"]), sender=TelegramSender("", ""),
        )
    note = outcome.note
    note["sample"] = SAMPLE_NOTICE
    if scenario.get("news"):
        note["news"] = sample_news(day)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{name}.json").write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    html_text = render_html(note)
    (out_dir / f"{name}.html").write_text(html_text, encoding="utf-8")
    pdf_path = html_to_pdf(html_text, out_dir / f"{name}.pdf")
    return {"name": name, "pdf": str(pdf_path) if pdf_path else "", "problems": note["problems"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Sample 주식노트 from made-up data")
    parser.add_argument("--out", default="stocknote-samples")
    args = parser.parse_args()
    for name, scenario in SCENARIOS.items():
        result = build(name, scenario, Path(args.out))
        print(f"{result['name']}: pdf={'yes' if result['pdf'] else 'no (HTML only)'} problems={result['problems']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
