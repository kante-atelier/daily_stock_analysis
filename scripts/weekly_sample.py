#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Make a sample 여의도 수첩 주간호 from MADE-UP data (no network, no AI, nothing sent).

Only the layout and the kind of content are being judged here. Every page is
stamped as a sample.

    python scripts/weekly_sample.py --out /tmp/weekly-sample
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.change_report.report import DISCLAIMER  # noqa: E402
from src.change_report.stocknote.pdf import html_to_pdf  # noqa: E402
from src.change_report.stocknote.weekly import WEEKLY_TITLE, render_weekly_html  # noqa: E402

SAMPLE_NOTICE = "견본 · 가짜 자료로 만든 양식 확인용입니다. 실제 시세·공시·일정이 아닙니다."


def sample_note() -> dict:
    days = ["2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    return {
        "title": WEEKLY_TITLE,
        "sample": SAMPLE_NOTICE,
        "week_label": "12월 둘째 주 (12.7~12.11)",
        "sent_label": "2026-12-13(일) 20:30 발송 · 금요일 밤 미국 장 마감까지 반영",
        "report_id": "KR-W-2026-50",
        "letter": [
            "선장님, 지난주는 반도체 두 종목이 코스피보다 앞서 갔고 정유 쪽은 유가 하락으로 뒤처진 한 주였습니다.",
            "다음 주는 월요일 관세청 수출 속보와 수요일 밤 미국 금리 결정가 가장 큰 일정입니다. "
            "두 일정 모두 반도체 두 종목에 직접 닿습니다.",
        ],
        "review": {
            "index": {"name": "코스피", "close": "2,748.31", "week_return": 1.4, "range": "주중 최저 2,702 · 최고 2,761"},
            "chart": {
                "title": "한 주 흐름(지난 금요일 종가 = 0%)", "source": "KRX 시세", "unit": "%", "x": days,
                "series": [
                    {"name": "코스피", "values": [0, 0.3, -0.3, 0.5, 1.1, 1.4], "dashed": True},
                    {"name": "삼성전자", "values": [0, 0.8, 0.2, 1.9, 2.7, 3.2]},
                    {"name": "S-Oil", "values": [0, -0.6, -1.4, -1.1, -2.3, -2.1]},
                ],
            },
            "stocks": [
                {"name": "삼성전자", "week_return": 3.2, "vs_index": 1.8, "verdict_start": "중립", "verdict_end": "상승",
                 "headline": "수요일 판정 바뀜, 외국인 4일 연속 순매수",
                 "diary": [
                     {"day": "월", "text": "특별한 변화 없음"},
                     {"day": "수", "mark": "판정 바뀜", "text": "중립에서 상승으로. 11월 메모리 수출액이 1년 전보다 늘어난 통계가 근거"},
                     {"day": "목", "text": "자기주식 취득 결과 보고 공시"},
                     {"day": "금", "text": "주가 +0.5%, 거래량은 20일 평균의 1.3배"},
                 ]},
                {"name": "SK하이닉스", "week_return": 4.1, "vs_index": 2.7, "verdict_start": "상승", "verdict_end": "상승",
                 "headline": "한 주 내내 상승 판정 유지",
                 "diary": [
                     {"day": "화", "text": "주가 -1.8%, 새 공시 없음. 판정 유지"},
                     {"day": "수", "text": "방송 두 곳에서 언급(클로징벨 라이브, 여의도 인사이트)"},
                     {"day": "금", "text": "주가 +2.2%, 20일 최고가"},
                 ]},
                {"name": "GS", "week_return": -0.4, "vs_index": -1.8, "verdict_start": "중립", "verdict_end": "중립",
                 "headline": "변화 적은 한 주", "diary": []},
                {"name": "S-Oil", "week_return": -2.1, "vs_index": -3.5, "verdict_start": "중립", "verdict_end": "하락",
                 "headline": "목요일 판정 바뀜, 유가 약세",
                 "diary": [
                     {"day": "화", "text": "두바이유 3일 연속 하락"},
                     {"day": "목", "mark": "판정 바뀜", "text": "중립에서 하락으로. 정제마진 지표가 2주 연속 내려간 것이 근거"},
                 ]},
                {"name": "한화에어로스페이스", "week_return": 0.9, "vs_index": -0.5, "verdict_start": "보류", "verdict_end": "중립",
                 "headline": "월요일 보류 풀림",
                 "diary": [
                     {"day": "월", "mark": "보류 해제", "text": "지난주 공급계약 정정 공시의 원문 확인이 끝나 보류를 풀고 중립으로"},
                     {"day": "금", "text": "단일판매·공급계약 체결 공시(계약 상대와 금액은 월요일 수첩에서 정리)"},
                 ]},
            ],
        },
        "scorecard": {
            "summary": "이번 주에 5거래일 채점이 끝난 판정은 4건이고 그중 3건이 맞았습니다. 지금까지 누적은 9건 가운데 6건입니다.",
            "method": "맞음은 판정을 보낸 다음 거래일 시가부터 5거래일째 종가까지 종목 수익률이 코스피 수익률보다 높았는지(상승 판정) "
                      "또는 낮았는지(하락 판정)로 정합니다. 중립과 보류는 채점하지 않습니다. 건수가 30건이 되기 전에는 실력으로 읽기 어렵습니다.",
            "rows": [
                {"date": "12.01", "name": "SK하이닉스", "verdict": "상승", "stock_return": 3.6, "index_return": 0.9, "result": "맞음"},
                {"date": "12.02", "name": "삼성전자", "verdict": "하락", "stock_return": 1.2, "index_return": 0.4, "result": "틀림"},
                {"date": "12.03", "name": "S-Oil", "verdict": "하락", "stock_return": -1.7, "index_return": 0.6, "result": "맞음"},
                {"date": "12.04", "name": "SK하이닉스", "verdict": "상승", "stock_return": 4.1, "index_return": 1.4, "result": "맞음"},
            ],
        },
        "broadcast_scorecard": {
            "summary": "방송이 한 달 전(11월 둘째 주)에 꼽은 유망주 5개 가운데 2개가 그 뒤 코스피보다 더 올랐습니다.",
            "method": "언급한 다음 거래일 시가부터 20거래일째 종가까지의 수익률입니다. 방송 의견을 채점한 것이며 멀린 판정과는 따로 셉니다.",
            "rows": [
                {"date": "11.10", "name": "HD현대일렉트릭", "who": "클로징벨 라이브", "stock_return": 8.4, "vs_index": 6.1},
                {"date": "11.11", "name": "알테오젠", "who": "여의도 인사이트", "stock_return": -5.2, "vs_index": -7.3},
                {"date": "11.11", "name": "삼양식품", "who": "마켓 브리핑", "stock_return": 3.9, "vs_index": 1.8},
                {"date": "11.12", "name": "에코프로비엠", "who": "클로징벨 라이브", "stock_return": -9.6, "vs_index": -11.4},
                {"date": "11.13", "name": "네이버", "who": "여의도 인사이트", "stock_return": 1.1, "vs_index": -0.7},
            ],
        },
        "monthly": [
            "관세청 11월 메모리 반도체 수출액: 1년 전보다 +18.2% (수요일 처음 확인, 삼성전자·SK하이닉스 관련)",
            "관세청 11월 원유 수입 단가: 배럴당 78.4달러, 전달보다 -3.1% (수요일 처음 확인, S-Oil·GS 관련)",
        ],
        "joker": "다섯 종목 가운데 두 종목이 반도체, 두 종목이 정유라서 미국 금리와 유가 두 가지에 한꺼번에 흔들릴 수 있습니다. "
                 "이번 주 상승 판정 두 건은 모두 같은 수출 통계 하나에 기대고 있습니다.",
        "preview": {
            "label": "12월 셋째 주 (12.14~12.18)",
            "calendar": [
                {"day": "14(월)", "event": "관세청 12월 1~10일 수출입 속보(오전 9시)", "related": "삼성전자, SK하이닉스", "source": "관세청", "key": True},
                {"day": "15(화)", "event": "미국 11월 소매판매(밤 10시 30분)", "related": "시장 전체", "source": "미국 상무부"},
                {"day": "16(수)", "event": "미국 금리 결정 회의 결과(17일 새벽 4시)", "related": "시장 전체", "source": "미국 연준", "key": True},
                {"day": "17(목)", "event": "미국 마이크론 실적 발표(18일 새벽)", "related": "삼성전자, SK하이닉스", "source": "회사 IR", "key": True},
                {"day": "17(목)", "event": "한국은행 11월 생산자물가", "related": "시장 전체", "source": "한국은행"},
                {"day": "18(금)", "event": "한화에어로스페이스 임시 주주총회", "related": "한화에어로스페이스", "source": "DART 공시", "key": True},
            ],
            "missing": ["GS, S-Oil: 다음 주에 예고된 공시·IR 일정을 찾지 못했습니다(없음과 확인 실패를 구분해 표시)."],
            "stocks": [
                {"name": "삼성전자", "verdict": "상승", "watch": [
                    "월요일 수출 속보에서 반도체 수출이 1년 전보다 줄면, 수요일에 판정을 바꾼 근거가 약해집니다.",
                    "목요일 밤 마이크론이 다음 분기 매출 전망을 낮추면 금요일 장 시작 반응을 봅니다."]},
                {"name": "SK하이닉스", "verdict": "상승", "watch": [
                    "위 두 일정이 그대로 해당됩니다.",
                    "20일 최고가 부근이라 거래량이 줄면서 밀리는지 봅니다."]},
                {"name": "GS", "verdict": "중립", "watch": ["예정된 일정 없음. 유가 흐름만 확인합니다."]},
                {"name": "S-Oil", "verdict": "하락", "watch": [
                    "정제마진 지표가 3주 만에 오르면 목요일 하락 판정의 근거가 사라집니다."]},
                {"name": "한화에어로스페이스", "verdict": "중립", "watch": [
                    "금요일 공급계약 공시의 금액이 지난해 매출의 몇 %인지 월요일 수첩에서 확인합니다.",
                    "금요일 임시 주주총회 안건과 결과 공시를 봅니다."]},
            ],
        },
        "sources": [
            "시세: KRX(종가 기준, 넥스트레이드 포함)", "공시: DART, KIND", "통계: 관세청, 한국은행 ECOS, KOSIS",
            "일정: 각 기관 공표 일정표, DART 공시", "방송: 마켓 브리핑, 클로징벨 라이브, 여의도 인사이트",
        ],
        "disclaimer": DISCLAIMER,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="/tmp/weekly-sample")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    html_text = render_weekly_html(sample_note())
    (out / "weekly-sample.html").write_text(html_text, encoding="utf-8")
    pdf = html_to_pdf(html_text, out / "weekly-sample.pdf")
    print(f"html={out / 'weekly-sample.html'} pdf={pdf}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
