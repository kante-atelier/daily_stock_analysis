# -*- coding: utf-8 -*-
"""Offline tests for the broadcast (YouTube) digest of the evening note."""

from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

from src.change_report import broadcast as bc
from src.change_report.llm import LLMResult
from src.change_report.models import Security
from src.change_report.settings import DEFAULT_PROGRAMS, Settings

KST = ZoneInfo("Asia/Seoul")
DAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 19, 40, tzinfo=KST)
SAMSUNG = Security(market="KR", code="005930", name="삼성전자")
GS = Security(market="KR", code="078930", name="GS")


def feed(entries):
    rows = "".join(
        f"<entry><yt:videoId>{vid}</yt:videoId><title>{title}</title>"
        f'<link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/><published>{published}</published></entry>'
        for vid, title, published in entries)
    return ('<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom" '
            f'xmlns:yt="http://www.youtube.com/xml/schemas/2015"><title>p</title>{rows}</feed>')


class Resp:
    def __init__(self, text="", payload=None, status_code=200):
        self.text, self._payload, self.status_code = text, payload, status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self._payload


def gemini_answer(picks=None, mentions=None):
    data = {
        "speakers": [{"name": "김장열", "affiliation": "유니스토리자산운용"}],
        "outlook": ["코스피는 반도체가 이끌며 2,950선 회복"],
        "sectors": ["반도체", "AI 전력기기"],
        "claims": [{"speaker": "김장열", "claim": "반도체 주도 지속", "basis": "수출 20% 증가", "condition": "환율 안정",
                    "counter": "", "time": "12:34"}],
        "charts": [{"what": "외국인 순매수 추이", "time": "20:01"}],
        "mentions": mentions if mentions is not None else [
            {"name": "삼성전자", "code": "", "speaker": "김장열", "stance": "긍정", "summary": "HBM 기대", "basis": "", "time": "15:00"}],
        "picks": picks if picks is not None else [
            {"name": "효성중공업", "code": "298040", "kind": "stock", "speaker": "김장열", "claim": "내년 실적 가장 크게 증가",
             "basis": "수주 잔고 11조", "condition": "데이터센터 투자 지속", "horizon": "1분기", "tone": "조건부",
             "has_numbers": True, "time": "31:10"},
            {"name": "중소형 반도체 장비", "code": "", "kind": "sector", "speaker": "장우진", "claim": "1월 순환매",
             "basis": "", "condition": "", "horizon": "", "tone": "단정", "has_numbers": True, "time": "1:02:03"}],
        "warnings": [{"name": "조선", "code": "", "kind": "sector", "speaker": "김장열", "claim": "단기 과열", "time": "40:00"}],
        "numbers_to_check": [{"text": "수주 잔고 11조", "speaker": "김장열", "time": "31:10"}],
    }
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(data, ensure_ascii=False)}]}}],
            "usageMetadata": {"totalTokenCount": 5000}}


class FakeWeb:
    def __init__(self, feeds, watch='"lengthSeconds":"3600"', gemini=None):
        self.feeds, self.watch, self.gemini = feeds, watch, gemini or gemini_answer()
        self.posts = []

    def get(self, url, **kwargs):
        if "feeds/videos.xml" in url:
            playlist = url.split("playlist_id=")[1]
            return Resp(text=self.feeds.get(playlist, feed([])))
        return Resp(text=self.watch)

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(json)
        return Resp(payload=self.gemini)


class ScriptedLLM:
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def complete_json(self, *, role, model, system, user, schema):
        self.calls.append({"role": role, "user": user})
        return LLMResult(data=self.answers[role], model=model, usage={"input_tokens": 10, "output_tokens": 5})


def closes(code, start, end):
    days = pd.bdate_range(end="2026-12-08", periods=80)
    base = 100.0 if code != "KS11" else 2500.0
    return pd.DataFrame({"Close": [base + i for i in range(80)]}, index=days)


PROGRAMS = bc.parse_programs(DEFAULT_PROGRAMS)


def make_desk(tmp_path, web, llm=None, **kwargs):
    kwargs.setdefault("transcript", lambda video_id: None)  # never reach YouTube from tests
    return bc.BroadcastDesk(
        data_dir=tmp_path, gemini_api_key="k", llm=llm, claude_model="claude-opus-5-5", http_get=web.get,
        http_post=web.post, price_reader=closes, resolve_code=lambda name: "", list_filings=lambda code, day: [
            {"date": "2026-11-20", "title": "단일판매ㆍ공급계약체결"}], **kwargs)


def test_programs_default_follow_three_playlists_with_briefing_window():
    names = [p.name for p in PROGRAMS]
    assert names == ["마켓 브리핑", "클로징벨 라이브", "여의도 인사이트"]
    assert PROGRAMS[0].window == ("15:00", "18:00") and PROGRAMS[1].window is None
    assert Settings.from_env().broadcast_programs.count("|") == 9


def test_only_todays_videos_inside_the_window_are_used(tmp_path):
    briefing = PROGRAMS[0].playlist_id
    web = FakeWeb({briefing: feed([
        ("a", "아침 시황", "2026-12-08T00:30:00+00:00"),     # 09:30 KST: outside the window
        ("b", "장 마감 브리핑", "2026-12-08T07:10:00+00:00"),  # 16:10 KST
        ("c", "어제 방송", "2026-12-07T07:10:00+00:00"),
    ])})
    videos = make_desk(tmp_path, web).videos_for(PROGRAMS[0], DAY, NOW)
    assert [video["video_id"] for video in videos] == ["b"]


def test_digest_end_to_end_keeps_speaker_times_and_checks_numbers(tmp_path):
    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    llm = ScriptedLLM({
        "broadcast_overview": {"common": ["반도체 주도"], "split": []},
        "broadcast_check": {"claims": [
            {"claim": "주가가 이미 올랐다", "kind": "사실", "result": "확인",
             "line": "최근 20거래일 주가 +12.3%로 이미 올랐다 [F2]"},      # number not in the facts -> line emptied
            {"claim": "수주가 늘고 있다", "kind": "사실", "result": "확인 못 함", "line": "공급계약 공시가 있다 [F5]"},
            {"claim": "HBM 실적이 좋아질 것", "kind": "전망", "result": "확인", "line": ""},  # a forecast is never judged
            {"claim": "영업이익 99조 달성", "kind": "사실", "result": "확인", "line": ""}],  # invented number -> row dropped
            "watch": "4분기 수주 감소"},
    })
    digest = make_desk(tmp_path, web, llm).run(DAY, NOW, [SAMSUNG, GS], news=[])
    assert digest["status"] == "ok"
    assert web.posts[0]["contents"][0]["parts"][0]["file_data"]["file_uri"].endswith("v=v1")
    assert digest["holdings"]["KR:005930"][0]["link"].endswith("&t=900s")
    assert digest["holdings"]["KR:078930"] == []
    today = digest["picks"]["today"]
    stock = next(p for p in today if p["kind"] == "stock")
    sector = next(p for p in today if p["kind"] == "sector")
    assert stock["affiliation"] == "유니스토리자산운용" and stock["check"]["verdict"] == "일부 확인"
    assert [(c["claim"], c["result"]) for c in stock["check"]["claims"]] == [
        ("주가가 이미 올랐다", "확인"), ("수주가 늘고 있다", "확인 못 함"), ("HBM 실적이 좋아질 것", "전망")]
    assert stock["check"]["lines"] == ["공급계약 공시가 있다 [F5]"]
    assert "check" not in sector  # sectors are not checked
    assert sector["has_numbers"] is False  # no figure in the basis: flagged
    # one Gemini call for one video, one check, no overview with a single program
    assert [call["role"] for call in llm.calls] == ["broadcast_check"]
    assert digest["picks"]["warnings"][0]["name"] == "조선"


def test_second_run_reuses_cached_video_and_recent_check(tmp_path):
    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    llm = ScriptedLLM({"broadcast_check": {"claims": [], "watch": ""}})
    make_desk(tmp_path, web, llm).run(DAY, NOW, [SAMSUNG])
    digest = make_desk(tmp_path, web, llm).run(DAY, NOW, [SAMSUNG])
    assert len(web.posts) == 1 and len(llm.calls) == 1
    assert digest["picks"]["today"][0]["check"]["reused"] is True


def test_checks_are_capped_per_day(tmp_path):
    picks = [{"name": f"종목{i}", "code": f"00000{i}", "kind": "stock", "speaker": "A", "claim": "오른다", "basis": "",
              "condition": "", "horizon": "", "tone": "관심", "has_numbers": False, "time": ""} for i in range(5)]
    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])}, gemini=gemini_answer(picks=picks))
    llm = ScriptedLLM({"broadcast_check": {"claims": [], "watch": ""}})
    digest = make_desk(tmp_path, web, llm, max_checks=3).run(DAY, NOW, [SAMSUNG])
    assert sum(1 for p in digest["picks"]["today"] if p.get("check")) == 3


def test_repeated_mentions_count_programs_and_move_since_first(tmp_path):
    desk = make_desk(tmp_path, FakeWeb({}))
    rows = [
        {"date": "2026-11-27", "program": "클로징벨 라이브", "name": "효성중공업", "code": "298040", "kind": "stock"},
        {"date": "2026-12-05", "program": "마켓 브리핑", "name": "효성중공업", "code": "298040", "kind": "stock"},
        {"date": "2026-12-08", "program": "여의도 인사이트", "name": "조선", "code": "", "kind": "sector"},
    ]
    repeated = desk.repeated(rows, DAY)
    assert len(repeated) == 1 and repeated[0]["count"] == 2 and len(repeated[0]["programs"]) == 2
    assert repeated[0]["move_pct"] is not None and repeated[0]["first"] == "2026-11-27"


def test_picks_ledger_is_never_trimmed_and_an_unreadable_one_is_set_aside(tmp_path):
    desk = make_desk(tmp_path, FakeWeb({}))
    path = desk.data_dir / "picks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    old_rows = [{"date": "2025-01-02", "program": "p", "name": "오래된 종목", "code": "000001", "kind": "stock"}]
    path.write_text(json.dumps(old_rows, ensure_ascii=False), encoding="utf-8")
    rows = desk.update_ledger([], DAY)
    assert rows == old_rows and json.loads(path.read_text(encoding="utf-8")) == old_rows

    path.write_text("{not json", encoding="utf-8")
    assert desk.update_ledger([], DAY) == []
    assert (desk.data_dir / f"picks.unreadable-{DAY.isoformat()}.json").read_text(encoding="utf-8") == "{not json"
    assert any("유망주 원장" in note for note in desk.notes)


def test_skips_live_or_members_only_and_never_raises_without_key(tmp_path):
    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])}, watch='"isLiveNow":true')
    digest = make_desk(tmp_path, web).run(DAY, NOW, [SAMSUNG])
    assert digest["status"] == "no_videos" and not web.posts
    assert any("생방송" in note for note in digest["notes"])
    off = bc.BroadcastDesk(data_dir=tmp_path, gemini_api_key="").run(DAY, NOW, [SAMSUNG])
    assert off["status"] == "off"


def test_text_and_note_rendering_show_label_and_stay_outside_the_verdict(tmp_path):
    from src.change_report.report import _esc
    from src.change_report.stocknote.render import _broadcast_pages, _stock_broadcast_box, _Terms

    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    llm = ScriptedLLM({"broadcast_check": {"claims": [
        {"claim": "공급계약이 있다", "kind": "사실", "result": "확인", "line": "공급계약 공시가 있다 [F5]"},
        {"claim": "실적이 는다", "kind": "사실", "result": "확인 못 함", "line": ""}], "watch": ""}})
    digest = make_desk(tmp_path, web, llm).run(DAY, NOW, [SAMSUNG])
    text = "\n".join(bc.render_messages(digest, _esc))
    assert "🤖 AI 확인 의견 ─ 일부 확인" in text and "· 확인: 공급계약이 있다" in text and "추천" not in text.replace("멀린이 고른", "")
    assert bc.holding_text(digest, SAMSUNG).startswith("클로징벨 라이브 · 김장열(유니스토리자산운용): HBM 기대")
    note = {"broadcast": digest, "stocks": [{"name": "삼성전자", "security": "KR:005930",
                                             "broadcast": {"status": "ok", "mentions": digest["holdings"]["KR:005930"]}}]}
    page = "".join(_broadcast_pages(note, _Terms(), []))
    assert "방송이 꼽은 유망 종목·업종" in page and "🤖 AI 확인 의견" in page and "⚠ 근거 숫자 없음" in page
    assert "t=1870s" in page  # video time link for 31:10
    assert "방송에서 나온 말" in _stock_broadcast_box(note["stocks"][0])


class VideoFailsWeb(FakeWeb):
    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(json)
        if "file_data" in json["contents"][0]["parts"][0]:
            return Resp(payload={}, status_code=500)
        return Resp(payload=self.gemini)


def test_video_first_and_captions_only_when_video_fails(tmp_path):
    closing = PROGRAMS[1].playlist_id
    snippets = [(0.0, "[음악]"), (2.0, "안녕하세요"), (40.0, "반도체 이야기"), (3700.0, "한 시간 뒤")]
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    digest = make_desk(tmp_path / "a", web, transcript=lambda vid: snippets).run(DAY, NOW, [SAMSUNG])
    assert len(web.posts) == 1 and "file_data" in web.posts[0]["contents"][0]["parts"][0]
    assert digest["programs"][0]["source"] == "영상"
    assert not (tmp_path / "a" / "broadcast" / "usage.json").exists()  # free preview path is not charged

    web = VideoFailsWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    digest = make_desk(tmp_path / "b", web, transcript=lambda vid: snippets).run(DAY, NOW, [SAMSUNG])
    parts = web.posts[1]["contents"][0]["parts"]
    assert "[0:02] 안녕하세요 반도체 이야기" in parts[0]["text"] and "[1:01:40] 한 시간 뒤" in parts[0]["text"]
    assert "음악" not in parts[0]["text"] and "mediaResolution" not in web.posts[1]["generationConfig"]
    assert digest["programs"][0]["source"] == "자막"
    assert json.loads((tmp_path / "b" / "broadcast" / "usage.json").read_text())["2026-12"] == 5000


def test_monthly_cap_stops_only_the_billed_caption_path(tmp_path):
    closing = PROGRAMS[1].playlist_id
    web = VideoFailsWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    (tmp_path / "broadcast").mkdir()
    (tmp_path / "broadcast" / "usage.json").write_text('{"2026-12": 9000000}')
    digest = make_desk(tmp_path, web, transcript=lambda vid: [(0.0, "자막")]).run(DAY, NOW, [SAMSUNG])
    assert digest["status"] == "no_videos" and len(web.posts) == 1  # the video try only
    assert any("이번 달 자막 분석 한도" in note for note in digest["notes"])


def test_preview_never_writes_the_picks_ledger_or_check_log(tmp_path):
    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    llm = ScriptedLLM({"broadcast_check": {"claims": [], "watch": ""}})
    digest = make_desk(tmp_path, web, llm, dry_run=True).run(DAY, NOW, [SAMSUNG])
    assert digest["status"] == "ok" and digest["picks"]["today"]
    assert not (tmp_path / "broadcast" / "picks.json").exists()
    assert not (tmp_path / "broadcast" / "checks.json").exists()
    assert (tmp_path / "broadcast" / "videos" / "v1.json").exists()  # the paid-for analysis is still kept


def test_missing_program_is_named_in_text_and_note(tmp_path):
    from src.change_report.report import _esc
    from src.change_report.stocknote.render import _broadcast_pages, _Terms

    closing = PROGRAMS[1].playlist_id
    web = FakeWeb({closing: feed([("v1", "클로징벨", "2026-12-08T06:20:00+00:00")])})
    digest = make_desk(tmp_path, web).run(DAY, NOW, [SAMSUNG])
    note = "마켓 브리핑: 장 마감 뒤(15:00~18:00) 재생목록에 올라온 영상이 없어 이번에는 빠짐"
    assert note in digest["notes"] and note in "\n".join(bc.render_messages(digest, _esc))
    empty = make_desk(tmp_path / "e", FakeWeb({})).run(DAY, NOW, [SAMSUNG])
    assert empty["status"] == "no_videos" and note in bc.render_messages(empty, _esc)[0]
    page = "".join(_broadcast_pages({"broadcast": empty, "stocks": []}, _Terms(), []))
    assert "오늘의 방송" in page and "마켓 브리핑" in page


def test_summary_rows_that_flip_the_captions_direction_are_dropped():
    # 2026-12-11: the captions said "내년 금리 인상 한 번" and the summary said "인하는 1회".
    snippets = [(1800.0, "어제 점도표가 두 번으로 바뀌었고"), (1809.0, "저희는 내년 금리 인상"),
                (1813.0, "한 번 유지하고 있습니다."), (1877.0, "금리 인상 속도를 좀 내지 않을 수"),
                (1890.0, "금리 인하는 두 번은 쉽지 않다"), (2338.0, "실적 전망도 상향 조정되거나")]
    analysis = {
        "outlook": ["시장은 반등을 기다림"],
        "claims": [{"speaker": "A", "claim": "내년 미국 기준금리 인하는 1회에 그칠 것", "basis": "", "condition": "",
                    "counter": "", "time": "30:09"},
                   {"speaker": "A", "claim": "물가를 확인하며 대응", "basis": "확인하는 과정", "condition": "",
                    "counter": "", "time": "39:00"}],
        "picks": [{"name": "반도체", "claim": "주도주", "basis": "금리 인하 기대", "condition": "", "time": "30:20"}],
        "warnings": [], "mentions": [], "numbers_to_check": [],
    }
    cleaned, dropped = bc.drop_flipped(analysis, snippets)
    # The flipped claim goes; a flipped side field is emptied but the pick stays for the ledger.
    assert [row["claim"] for row in cleaned["claims"]] == ["물가를 확인하며 대응"]
    assert cleaned["picks"][0]["name"] == "반도체" and cleaned["picks"][0]["basis"] == ""
    assert len(dropped) == 2 and all("인하↔인상" in line for line in dropped)
    # "확인하다" is not "인하"; no captions means no check.
    assert bc.flipped_words("확인하는 과정", "금리 인상") == []
    assert bc.drop_flipped(analysis, []) == (analysis, [])


def test_card_label_comes_from_the_fact_claims_only():
    fact = lambda result: {"kind": "사실", "result": result}
    assert bc.overall_verdict([fact("확인"), fact("확인")]) == "확인"
    assert bc.overall_verdict([fact("확인"), fact("확인 못 함")]) == "일부 확인"
    assert bc.overall_verdict([fact("확인"), fact("반대 자료 있음")]) == "반대 자료 있음"
    assert bc.overall_verdict([{"kind": "전망", "result": "전망"}]) == "확인 못 함"
    assert bc.overall_verdict([]) == "확인 못 함"


def test_auditor_opinion_keeps_judgement_but_drops_made_up_numbers():
    from src.change_report.broadcast import parse_check

    numbered = ["F1. 최근 60거래일 주가 +42.6%"]
    data = {"opinion": "근거가 약해 보입니다. 60거래일에 +42.6% 올라 기대가 이미 가격에 들어갔을 수 있습니다. 목표가는 12,000원입니다.",
            "claims": [], "watch": ""}
    opinion = parse_check(data, numbered, {"claim": "실적 개선", "basis": ""})["opinion"]
    assert "근거가 약해" in opinion and "+42.6%" in opinion
    assert "12,000" not in opinion
    # "보다" ends in 다 but is not the end of a sentence: the sentence stays whole.
    whole = parse_check({"opinion": "지금 들어가면 이미 나온 좋은 실적보다 앞으로의 걱정이 더 크게 보입니다.", "claims": [], "watch": ""},
                        numbered, {"claim": "", "basis": ""})["opinion"]
    assert whole.endswith("더 크게 보입니다.")
