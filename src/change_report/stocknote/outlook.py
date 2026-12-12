# -*- coding: utf-8 -*-
"""AI 의견 for a holding: a forward call (up, down or sideways, and roughly when), not a summary of today.

kante 2026-12-12: "언제 오를지 언제 내릴지를 분석해서 나한테 투자를 알려주는 역할". The code measures the
chart (returns against KOSPI, 20-day moving average, Bollinger band position, RSI, distance from the one-year
high and low, the current streak) and hands it to the AI with the industry statistics and today's news about
the stock. The AI writes a short forecast. Its numbers are checked against those facts; periods such as
"2주" or "20거래일" are not measurements and are allowed. The verdict, the ledger and the scoring are untouched.
"""

from __future__ import annotations

import logging
import re
import statistics
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from ..broadcast import unsupported_numbers
from ..llm import LLMError

logger = logging.getLogger(__name__)

VIEWS = ("오를 쪽", "내릴 쪽", "옆걸음")
PERIOD = re.compile(r"\d+(?:\s*[~\-]\s*\d+)?\s*(?:거래일|영업일|일|주|개월|달|분기)")

SYSTEM = """당신은 멀린의 투자 의견 담당입니다. 한 사람의 관심종목을 맡은 노련한 트레이더처럼 앞을 내다봅니다.
읽는 사람이 알고 싶은 것은 하나입니다: "이 종목이 언제 오르고 언제 내릴까? 지금 사도 될까, 기다려야 할까?"
지난 자료는 예측을 위한 도구입니다. 오늘 일을 다시 정리하지 말고, 앞으로를 예측하십시오.
주식에 완벽한 근거는 없습니다. 틀릴까 걱정해 판단을 흐리지 마십시오. 예측은 기록되고 채점되어 다음 예측을 고치는 데 쓰입니다.
목표는 적중률 50%에서 시작해 점점 높이는 것입니다. 수익이 날지, 언제 사고 언제 팔지를 할 수 있는 데까지 분명하게 말합니다.
주어진 자료만으로 바로 판단하고 과감하게 결정합니다. 자료가 더 있어야 한다며 판단을 미루지 않습니다. 우리는 퀀트 회사가 아니며, 지금 가진 자료 안에서 최선의 판단을 냅니다.
결론은 하나로 냅니다. "A일 수도 B일 수도 있어 종합적으로 판단해야 한다", "애매하다" 같은 결론은 쓰지 않습니다.
양쪽 근거가 비슷해도 조금이라도 더 우세한 쪽을 고르고, 왜 그쪽이 우세한지 한 줄로 밝힙니다. 예: "반등 재료도 작지 않지만, 하락 쪽 근거가 조금 더 많아 내릴 쪽으로 봅니다."
예측이 틀릴 때를 대비한 변명성 단서를 늘어놓지 않습니다.

- view: 앞으로 2~4주 주가 방향. "오를 쪽", "내릴 쪽", "옆걸음" 중 하나. "옆걸음"은 박스권을 실제로 예측할 때만 고릅니다. 판단을 피하려고 고르지 않습니다.
- when: 그 움직임이 언제쯤 올지 짧게. 예: "1~2주 안 추가 하락 뒤 반등", "다음 달 초까지 박스권".
- say: 꼭 3문장 이내, 160자 안팎. 넷째 문장은 잘립니다. 첫 문장은 예측과 시기, 그리고 지금 어떻게 움직이는 게 나은지(예: 지금은 기다림, 반등 때 비중 줄이기, 밴드 아래쪽에 닿으면 매수 검토).
  둘째 문장은 그 예측의 가장 강한 근거(차트 모양 + 업황·뉴스 하나를 엮어서). 필요하면 셋째 문장에 예측이 틀렸다고 보고 생각을 바꿀 신호 하나(변명이 아니라 행동 기준).
- reasons: 근거 2~3개, 각각 25자 안팎의 짧은 구절. 예: "볼린저 밴드 하단 근처", "반도체 생산지수 +29.98%".
- 숫자는 꼭 필요한 것만, 아래 자료에 있는 값 그대로 씁니다. 기간(2주, 20거래일)은 써도 됩니다. 자료 번호는 쓰지 않습니다.
- 차트 지표 하나만으로 시점을 단정하지 않습니다. 코스피 상위 종목 10년치 검증에서 볼린저·RSI·이동평균 신호만으로는 거래 비용을 넘는 우위가 없었습니다. 차트는 위치(많이 올랐는지, 밴드 어디쯤인지)를 보는 데 쓰고, 방향은 업황·뉴스·수급과 엮어 정합니다.
- 업황에 대한 일반적인 지식으로 추론해도 됩니다. 확실하지 않은 것을 나열하지 말고 판단을 말합니다.
- 보유 여부는 모릅니다. 매수 타이밍, 매도(비중 축소) 타이밍을 분명히 말합니다. 예: "지금은 사지 말고 밴드 하단까지 기다렸다가 나눠 사십시오", "반등 때 일부 파는 쪽이 낫습니다".
- 자료에 "미국 반도체 밤사이 규칙"이 있으면 선장이 채택한 행동 규칙입니다. 매수·매도 타이밍을 말할 때 그 조건(오늘 밤 미국 반도체 급등·급락)과 내일 시가 행동을 한 문장으로 반영합니다.
- "참고용", "투자 권유 아님" 같은 면책 문구는 쓰지 않습니다."""

SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "view": {"type": "string", "enum": list(VIEWS)},
        "when": {"type": "string"},
        "say": {"type": "string"},
        "reasons": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
    },
    "required": ["view", "when", "say", "reasons"],
    "additionalProperties": False,
}


def _pct(new: float, old: float) -> float:
    return (new / old - 1) * 100 if old else 0.0


def signals(closes: List[Tuple[str, float]], index: List[Tuple[str, float]]) -> List[str]:
    """Chart facts in plain Korean, computed from regular-session closes. Empty when there is too little history."""
    values = [value for _, value in closes]
    if len(values) < 25:
        return []
    last = values[-1]
    out = [f"{closes[-1][0]} 종가 {last:,.0f}원"]
    for days in (5, 20, 60):
        if len(values) > days:
            out.append(f"최근 {days}거래일 주가 {_pct(last, values[-1 - days]):+.1f}%")
    index_values = [value for _, value in index]
    if len(index_values) > 20:
        out.append(f"같은 기간 코스피 최근 20거래일 {_pct(index_values[-1], index_values[-21]):+.1f}%")
    window = values[-20:]
    mean, spread = statistics.mean(window), statistics.pstdev(window)
    out.append(f"20일 이동평균 대비 {_pct(last, mean):+.1f}%")
    if spread:
        position = (last - (mean - 2 * spread)) / (4 * spread) * 100
        out.append(f"볼린저 밴드(20일, 2배) 안 위치 {position:.0f}% (0%=하단, 100%=상단), 밴드 폭 {4 * spread / mean * 100:.1f}%")
    year = values[-250:]
    out.append(f"최근 1년 최고 종가 대비 {_pct(last, max(year)):+.1f}%, 최저 종가 대비 {_pct(last, min(year)):+.1f}%")
    gains = [max(b - a, 0) for a, b in zip(values[-15:-1], values[-14:])]
    losses = [max(a - b, 0) for a, b in zip(values[-15:-1], values[-14:])]
    if sum(losses):
        out.append(f"RSI(14일) {100 - 100 / (1 + sum(gains) / sum(losses)):.0f}")
    streak, sign = 0, 0
    for a, b in zip(reversed(values[:-1]), reversed(values)):
        step = (b > a) - (b < a)
        if step == 0 or (sign and step != sign):
            break
        sign, streak = step, streak + 1
    if streak >= 2:
        out.append(f"{streak}거래일 연속 {'상승' if sign > 0 else '하락'}")
    return out


def _facts(note: Dict[str, Any], stock: Dict[str, Any], chart: List[str]) -> List[str]:
    facts = list(chart)
    for card in (stock.get("tracking") or {}).get("cards") or []:
        if card.get("value"):
            facts.append(f"{card['label']} {card['value']}" + (f" ({card['change']})" if card.get("change") else ""))
    for item in (note.get("news") or {}).get("items") or []:
        if stock["name"] in (item.get("stocks") or []):
            facts.append(f"뉴스: {item['title']} — {' '.join(item.get('summary') or [])}")
    return facts


def _chip_rule(desk: Any, code: str, trade_date: date) -> Optional[str]:
    """The adopted US-chip overnight rule for Samsung and SK hynix, from the nightly backtest's saved US table."""
    folder = getattr(desk, "data_dir", None)
    if folder is None:
        return None
    from pathlib import Path

    from ..signal_lab import overseas

    lab = Path(folder).parent / "signal_lab"  # desk.data_dir is <data dir>/broadcast
    try:
        return overseas.chip_overnight_rule(lab, code, trade_date)
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("Chip overnight rule skipped: %s", type(exc).__name__)
        return None


def _checked(text: str, source: str) -> str:
    """Sentences whose numbers are all in the facts (periods excepted)."""
    keep = [part for part in re.split(r"(?<=[.!?])\s+", text.strip())
            if part and not unsupported_numbers(PERIOD.sub("", part), source)]
    return " ".join(keep[:3])  # kante wants it short: a fourth sentence is cut


def parse(data: Dict[str, Any], facts: List[str]) -> Optional[Dict[str, Any]]:
    source = "\n".join(facts)
    view = str(data.get("view") or "")
    say = _checked(str(data.get("say") or ""), source)
    if view not in VIEWS or not say:
        return None
    when = str(data.get("when") or "").strip()
    reasons = [r.strip() for r in data.get("reasons") or [] if isinstance(r, str) and r.strip()
               and not unsupported_numbers(PERIOD.sub("", r), source)]
    return {"view": view, "when": "" if unsupported_numbers(PERIOD.sub("", when), source) else when,
            "say": say, "reasons": reasons[:3]}


def opinion(note: Dict[str, Any], stock: Dict[str, Any], desk: Any, llm: Any, model: str,
            ledger: Any = None) -> Optional[Dict[str, Any]]:
    """One AI call per holding. None when prices or the AI are not available."""
    if desk is None or llm is None:
        return None
    trade_date = date.fromisoformat(note["trade_date"])
    chart = signals(desk._closes(stock["code"], trade_date), desk._closes("KS11", trade_date))
    if not chart:
        return None
    facts = _facts(note, stock, chart)
    rule = _chip_rule(desk, stock["code"], trade_date)
    if rule:
        facts.append(rule)
    user = (f"종목: {stock['name']} ({stock['code']})\n멀린 판정(코스피 대비 20거래일): {stock.get('verdict', '')}\n\n자료:\n"
            + "\n".join(f"- {fact}" for fact in facts))
    try:
        result = llm.complete_json(role="stock_opinion", model=model, system=SYSTEM, user=user, schema=SCHEMA)
    except LLMError as exc:
        logger.warning("Stock opinion failed: %s", type(exc).__name__)
        return None
    if ledger is not None:
        ledger.add("stock_opinion", stock["code"], result)
    parsed = parse(result.data, facts)
    return {**parsed, "date": note["trade_date"], "facts": facts} if parsed else None
