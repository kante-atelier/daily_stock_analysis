# -*- coding: utf-8 -*-
"""The 멀린 테크놀로지 pages for the vault, written from the registry and the test results.

Nobody edits these by hand: the registry is the source, so what the vault says a technique
is always matches what the code runs. A rejected or retired technique keeps its page, so
the same idea is not tested twice.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from . import backtest, costs, daily

FOLDER = "멀린 테크놀로지"
_STATUS = {backtest.ADOPTED: "채택", backtest.REJECTED: "폐기", backtest.INSUFFICIENT: "시험 중(표본 부족)"}


def _front(title: str, today: str, created: str) -> str:
    return (f"---\ndoc_type: report\nproject: 해적단\nstatus: active\ncreated: {created}\n"
            f"last_updated: {today}\ntitle: \"{title}\"\n---\n\n")


def _rate(value: Optional[float]) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def _number(value: Optional[float], digits: int = 2) -> str:
    return "-" if value is None else f"{value:+.{digits}f}"


def _state(row: Dict[str, Any], live_row: Optional[Dict[str, Any]]) -> str:
    if live_row and live_row.get("state") == daily.RETIRED:
        return "폐기(실전에서 안 통함)"
    return _STATUS[row["status"]]


def _overall(tested: Dict[str, Any], live_rows: Dict[str, Any]) -> str:
    states = {_state(row, live_rows.get(h)) for h, row in tested["horizons"].items()}
    for word in ("채택", "시험 중(표본 부족)"):
        if word in states:
            return word
    return "폐기"


def build(registry: Dict[str, Any], results: Dict[str, Any], live: Optional[Dict[str, Any]] = None,
          board: Optional[Dict[str, Any]] = None, today: str = "") -> Dict[str, str]:
    """{relative path: markdown} for the whole 멀린 테크놀로지 folder."""
    live, created, rules = live or {}, registry["registered"], registry["rules"]
    pages: Dict[str, str] = {}
    listing: List[str] = [
        _front("멀린 테크놀로지: 기법 목록", today, created),
        "멀린이 쓰는 기법의 장부입니다. 기법은 가설을 먼저 적고, 과거 가격으로 시험한 뒤, 통과한 것만 씁니다.\n\n",
        f"시험 범위: 종목 {results.get('universe', 0)}개, {results.get('from', '-')} ~ {results.get('to', '-')}. "
        f"{results.get('split_date', '-')}까지를 찾는 기간, 그 뒤를 확인 기간으로 나눴습니다. "
        f"세어 본 가설은 모두 {results.get('hypotheses_tested', 0)}개입니다. 가설이 많으면 운으로 통과하는 것이 생깁니다. "
        f"아무 효과가 없어도 약 {results.get('expected_lucky_adoptions', 0)}칸은 채택될 수 있으니, 채택 칸 수가 이보다 "
        "뚜렷이 많을 때만 우연이 아니라고 봅니다.\n\n",
        "| 기법 | 가설 | 상태 | 버전 |\n| --- | --- | --- | --- |\n",
    ]
    for name, technique in registry["techniques"].items():
        tested = results.get("techniques", {}).get(name)
        state = _overall(tested, live.get(name, {})) if tested else "시험 전"
        expect = "오름" if technique["expect"] == "up" else "내림"
        listing.append(f"| [[기법/{technique['name']}]] | {expect} | {state} | v{technique['version']} |\n")
        body = [
            _front(f"기법: {technique['name']}", today, created),
            f"- 정의: {technique['definition']}\n- 가설: {technique['hypothesis']} (예상 방향: {expect})\n"
            f"- 등록일: {technique.get('registered', created)} · 버전: v{technique['version']} · 코드 이름: `{name}`"
            + (f" · 원래 전략: `{technique['origin']}`" if technique.get("origin") else "") + "\n\n",
        ]
        if tested:
            body.append("## 과거 시험 결과\n\n| 기간 | 상태 | 건수 | 오른 비율 | 평소 | 시장 대비 | 찾는 기간 | 확인 기간 | 확인 t값 | 비용 뺀 우위 |\n"
                        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |\n")
            for horizon, row in tested["horizons"].items():
                body.append(
                    f"| {horizon}거래일 | {_state(row, live.get(name, {}).get(horizon))} | {row['events']} | {_rate(row['up_rate'])} | "
                    f"{_rate(row['base_up_rate'])} | {_number(row['excess_pct'])}%p | {_number(row['discovery']['excess_pct'])}%p | "
                    f"{_number(row['validation']['excess_pct'])}%p | {_number(row['validation']['t'], 1)} | "
                    f"{_number(row['edge_after_cost_pct'])}%p |\n")
            body.append("\n시장 대비는 같은 날 같은 기간에 전체 종목이 낸 평균 수익과의 차이입니다.\n")
        if live.get(name):
            body.append("\n## 등록 뒤 실전 기록\n\n| 기간 | 상태 | 최근 건수 | 오른 비율 | 시장 대비 |\n| --- | --- | --- | --- | --- |\n")
            words = {daily.LIVE: "통함", daily.RETIRED: "끔", daily.WAITING: "쌓는 중"}
            for horizon, row in live[name].items():
                body.append(f"| {horizon}거래일 | {words[row['state']]} | {row['events']} | {_rate(row['up_rate'])} | "
                            f"{_number(row['excess_pct'])}%p |\n")
        pages[f"기법/{technique['name']}.md"] = "".join(body)
    adopted_pairs = [(name, horizon, row) for name, pair in results.get("pairs", {}).items()
                     for horizon, row in pair["horizons"].items() if row["status"] == backtest.ADOPTED]
    if adopted_pairs:
        listing.append("\n## 두 기법이 겹칠 때 통과한 조합\n\n| 조합 | 기간 | 건수 | 오른 비율 | 시장 대비 | 비용 뺀 우위 |\n| --- | --- | --- | --- | --- | --- |\n")
        for name, horizon, row in adopted_pairs:
            label = " + ".join(registry["techniques"][part]["name"] for part in name.split("+"))
            listing.append(f"| {label} | {horizon}거래일 | {row['events']} | {_rate(row['up_rate'])} | "
                           f"{_number(row['excess_pct'])}%p | {_number(row['edge_after_cost_pct'])}%p |\n")
    if registry.get("not_price_rules"):
        listing.append("\n## 가격 규칙으로 시험할 수 없는 전략\n\n원래 전략 목록에 있지만 가격 자료만으로는 규칙을 고정할 수 없어 "
                       "이 장부에서 시험하지 않습니다.\n\n| 전략 | 이유 |\n| --- | --- |\n")
        listing.extend(f"| `{name}` | {why} |\n" for name, why in registry["not_price_rules"].items())
    pages["기법 목록.md"] = "".join(listing)

    cost = rules["costs"]
    common = [
        _front("멀린 테크놀로지: 공통 규칙", today, created),
        "## 거래 비용\n\n"
        f"- 팔 때 세금 {cost['sell_tax_pct']:.2f}%, 수수료 한쪽 {cost['commission_pct_per_side']:.3f}%, 호가 차이 한쪽 {cost['slippage_pct_per_side']:.2f}%.\n"
        f"- 한 번 사고파는 데 {costs.round_trip_pct(rules):.2f}%.\n\n"
        "## 매매 문턱\n\n"
        f"- 방향 예측은 매일 하나로 냅니다. 매매 의견은 검증된 우위가 {costs.action_threshold_pct(rules):.2f}%"
        f"(왕복 비용의 {rules['action_multiple']:.0f}배)를 넘을 때만 냅니다. 넘지 않으면 결론은 「그대로 둔다」입니다.\n\n"
        "## 채택과 폐기\n\n"
        f"- 찾는 기간과 확인 기간 모두에서 가설 방향으로 시장을 이기고, 확인 기간 t값이 {rules['adopt']['min_t_registered']} 이상, "
        f"확인 기간 건수가 {rules['adopt']['min_events_validation']}건 이상이면 채택합니다.\n"
        f"- 가설을 먼저 적지 않은 조합은 t값 {rules['adopt']['min_t_generated']} 이상이어야 합니다.\n"
        f"- 채택한 기법도 등록 뒤 최근 {rules['retire']['recent_events']}건이 시장을 못 이기면 끕니다.\n\n"
        "## 확신 등급과 비중\n\n",
    ]
    weights = (board or {}).get("weights")
    if weights and weights["basis"] == "half_kelly":
        common.append("등급별 실제 성적으로 계산한 비중(켈리 공식의 절반)입니다.\n\n| 등급 | 자금 대비 비중 |\n| --- | --- |\n")
        common.extend(f"| {grade} | {share * 100:.1f}% |\n" for grade, share in weights["share_of_capital"].items())
        if not weights["grades_in_order"]:
            common.append("\n등급 순서와 실제 성적 순서가 맞지 않습니다. 등급 기준을 다시 봐야 합니다.\n")
    else:
        ratio = rules["sizing"]["default_ratio"]
        common.append(f"등급별 예측이 {rules['sizing']['min_calls']}건씩 쌓이기 전에는 "
                      + " : ".join(f"{grade} {value}" for grade, value in ratio.items()) + " 비율로 둡니다.\n")
    if board and board.get("sources"):
        common.append("\n## 신호별 성적 (같은 잣대)\n\n| 신호 | 기간 | 건수 | 적중률 | 따랐을 때 평균 | 비용 뺀 평균 |\n| --- | --- | --- | --- | --- | --- |\n")
        labels = {"verdict": "판정 프로그램", "ai_call": "AI 의견", "broadcast_pick": "방송 추천"}
        for source, by_horizon in board["sources"].items():
            for horizon, row in by_horizon.items():
                if row["n"]:
                    common.append(f"| {labels.get(source, source)} | {horizon}거래일 | {row['n']} | {_rate(row['hit_rate'])} | "
                                  f"{_number(row['mean_followed_pct'])}% | {_number(row['mean_after_cost_pct'])}% |\n")
    pages["공통 규칙.md"] = "".join(common)
    return pages


def write(pages: Dict[str, str], root: Path) -> List[Path]:
    written = []
    for relative, text in pages.items():
        path = Path(root) / FOLDER / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written
