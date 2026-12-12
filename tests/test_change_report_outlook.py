from src.change_report.stocknote import outlook


def _closes(n=60, start=100.0, step=1.0):
    return [(f"2026-10-{i:02d}", start + i * step) for i in range(n)]


def test_signals_measure_the_chart_and_skip_short_history():
    assert outlook.signals(_closes(10), _closes(10)) == []
    found = " ".join(outlook.signals(_closes(), _closes()))
    assert "볼린저 밴드" in found and "20일 이동평균" in found and "연속 상승" in found


def test_parse_keeps_three_sentences_and_drops_made_up_numbers():
    facts = ["최근 20거래일 주가 -14.6%", "RSI(14일) 49"]
    data = {"view": "내릴 쪽", "when": "1~2주 안 추가 하락",
            "say": "1~2주는 더 밀릴 것으로 봅니다. 20거래일 -14.6%로 흐름이 약합니다. 목표가는 150,000원입니다. 넷째 문장. 다섯째 문장.",
            "reasons": ["RSI 49", "PER 8배"]}
    out = outlook.parse(data, facts)
    assert out["view"] == "내릴 쪽" and out["when"] == "1~2주 안 추가 하락"
    assert "150,000" not in out["say"] and out["say"].endswith("넷째 문장.") and "다섯째" not in out["say"]
    assert out["reasons"] == ["RSI 49"]
    assert outlook.parse({**data, "view": "몰라"}, facts) is None
