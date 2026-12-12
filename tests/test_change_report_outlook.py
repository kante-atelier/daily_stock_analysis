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


def test_the_chip_overnight_rule_reaches_samsung_and_hynix_opinions_only(tmp_path):
    import numpy as np
    import pandas as pd

    from src.change_report.signal_lab import overseas
    from src.change_report.stocknote import outlook

    days = pd.bdate_range(end="2026-12-11", periods=400)
    close = 1000.0 * np.cumprod(1.0 + np.random.default_rng(3).normal(0.0, 0.02, len(days)))
    (tmp_path / "signal_lab" / "us").mkdir(parents=True)
    pd.DataFrame({"Close": close}, index=days).to_csv(tmp_path / "signal_lab" / "us" / "SOX.csv")
    lab = tmp_path / "signal_lab"
    rule = overseas.chip_overnight_rule(lab, "000660", pd.Timestamp("2026-12-11"))
    assert rule and "시가 추격 매수 금지" in rule and "시가 투매 금지" in rule
    assert overseas.chip_overnight_rule(lab, "078930", pd.Timestamp("2026-12-11")) is None  # GS is not a chip stock
    assert overseas.chip_overnight_rule(lab, "000660", pd.Timestamp("2027-01-30")) is None  # stale US table

    class Desk:
        data_dir = tmp_path / "broadcast"

        def _closes(self, code, trade_date):
            return _closes()

    class LLM:
        def complete_json(self, **kwargs):
            self.user = kwargs["user"]
            return type("R", (), {"data": {"view": "오를 쪽", "when": "1~2주", "say": "오를 쪽입니다.", "reasons": []}})()

    llm = LLM()
    note = {"trade_date": "2026-12-11"}
    view = outlook.opinion(note, {"code": "000660", "name": "SK하이닉스"}, Desk(), llm, "m")
    assert view and "미국 반도체 밤사이 규칙" in llm.user and any("밤사이 규칙" in fact for fact in view["facts"])
    outlook.opinion(note, {"code": "005380", "name": "현대차"}, Desk(), llm, "m")
    assert "미국 반도체 밤사이 규칙" not in llm.user
