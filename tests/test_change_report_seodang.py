# -*- coding: utf-8 -*-
"""서당 layout hand-off: its page is used when complete, Merlin's own layout otherwise."""

import json
from pathlib import Path

import pytest

from src.change_report.stocknote import publish, seodang

NOTE = {
    "report_id": "KR-2026-12-10-DAILY-V1", "title": "여의도 수첩", "trade_date": "2026-12-10",
    "stocks": [{"name": "삼성전자", "verdict": "중립", "cards": [{"value": "186,700원"}]}],
    "lock": {"hash": "ab" * 32}, "disclaimer": "투자 권유가 아닙니다.",
}
GOOD = """
import json, sys
note = json.load(open(sys.argv[2], encoding="utf-8"))
stock = note["stocks"][0]
text = " ".join(["SEODANG", note["trade_date"], note["lock"]["hash"], note["disclaimer"], stock["name"], stock["verdict"], PRICE])
open(sys.argv[4], "w", encoding="utf-8").write("<html>" + text + "</html>")
"""


@pytest.fixture
def make(tmp_path, monkeypatch):
    printed = []

    def fake_pdf(text, out, **kwargs):
        printed.append(text)
        Path(out).write_bytes(b"%PDF")
        return Path(out)

    monkeypatch.setattr(publish, "render_html", lambda note: "MERLIN")
    monkeypatch.setattr(publish, "verify_note", lambda note: True)
    monkeypatch.setattr(publish, "html_to_pdf", fake_pdf)

    def run(code, locked=NOTE["lock"]["hash"]):
        script = tmp_path / "stock_note.py"
        if code is not None:
            script.write_text(code, encoding="utf-8")
        return publish.make_files(json.loads(json.dumps(NOTE)), tmp_path, locked, seodang_script=str(script)), printed
    return run


def test_complete_seodang_page_is_printed(make):
    files, printed = make(GOOD.replace("PRICE", 'stock["cards"][0]["value"]'))
    assert len(printed) == 1 and "SEODANG" in printed[0] and files.problems == []
    assert files.pdf_path.name == "여의도 수첩 2026-12-10.pdf"


@pytest.mark.parametrize("code, reason", [
    (None, "파일이 없음"),
    ("raise SystemExit(3)", "조판 오류"),
    ("pass", "읽지 못함"),
    (GOOD.replace("PRICE", '"187,000원"'), "빠진 내용"),
    ("import time; time.sleep(30)", "시간 초과"),
])
def test_any_seodang_failure_falls_back_to_merlins_layout(make, monkeypatch, code, reason):
    if reason == "시간 초과":
        monkeypatch.setattr(publish, "typeset", lambda *args: seodang.typeset(*args, timeout=1))
    files, printed = make(code)
    assert printed == ["MERLIN"] and files.pdf_path is not None
    assert len(files.problems) == 1 and reason in files.problems[0] and "기본 양식" in files.problems[0]


def test_unprintable_seodang_page_falls_back(make, monkeypatch):
    monkeypatch.setattr(publish, "html_to_pdf", lambda text, out, **kwargs: None if "SEODANG" in text else Path(out))
    files, _ = make(GOOD.replace("PRICE", 'stock["cards"][0]["value"]'))
    assert files.pdf_path is not None and "PDF로 바꾸지 못함" in files.problems[0]


def test_lock_mismatch_still_stops_every_pdf(make):
    files, printed = make(GOOD.replace("PRICE", 'stock["cards"][0]["value"]'), locked="0" * 64)
    assert files.pdf_path is None and printed == []
