# -*- coding: utf-8 -*-
"""Offline tests for the YouTube broadcast analysis service."""

import json
from datetime import datetime, timezone

import pytest

from src.services.youtube_broadcast_service import (
    YouTubeBroadcastService,
    YouTubeBroadcastSettings,
    parse_gemini_json,
    parse_watch_page,
    stock_matches,
)

CHANNEL_ID = "UCabcdefghijklmnopqrstuv"
NOW = datetime(2026, 12, 8, 23, 0, tzinfo=timezone.utc)  # 2026-12-09 08:00 KST

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns="http://www.w3.org/2005/Atom">
 <title>테스트채널</title>
 <entry><yt:videoId>vidNew00001</yt:videoId><title>오늘 시장 전망</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=vidNew00001"/>
  <published>2026-12-08T21:00:00+00:00</published></entry>
 <entry><yt:videoId>vidLive0001</yt:videoId><title>라이브 중</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=vidLive0001"/>
  <published>2026-12-08T22:00:00+00:00</published></entry>
 <entry><yt:videoId>vidShort001</yt:videoId><title>쇼츠</title>
  <link rel="alternate" href="https://www.youtube.com/shorts/vidShort001"/>
  <published>2026-12-08T22:30:00+00:00</published></entry>
 <entry><yt:videoId>vidOld00001</yt:videoId><title>지난주 영상</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=vidOld00001"/>
  <published>2026-12-01T21:00:00+00:00</published></entry>
</feed>"""

WATCH_OK = '{"playabilityStatus":{"status":"OK"},"videoDetails":{"lengthSeconds":"5400","isLiveContent":true}}'
WATCH_LIVE = '{"playabilityStatus":{"status":"OK"},"lengthSeconds":"0","isLiveNow":true}'

GEMINI_RESULT = {
    "summary": "반도체 중심 강세 전망",
    "market_outlook": "코스피 박스권 상단 돌파 시도",
    "overall_stance": "bullish",
    "key_points": ["외국인 순매수"],
    "stocks": [
        {"name": "삼성전자", "code": "005930", "stance": "bullish", "reasoning": "HBM 수주", "charts": "주봉 차트"},
        {"name": "카카오", "code": "", "stance": "bearish", "reasoning": "실적 부진", "charts": ""},
    ],
}


class FakeResponse:
    def __init__(self, text="", status_code=200, payload=None):
        self.text = text
        self.content = text.encode("utf-8")
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.posts = []

    def get(self, url, **kwargs):
        if "feeds/videos.xml" in url:
            return FakeResponse(RSS)
        if "vidLive0001" in url:
            return FakeResponse(WATCH_LIVE)
        if "watch?v=" in url:
            return FakeResponse(WATCH_OK)
        return FakeResponse(f'<link rel="canonical" href="https://www.youtube.com/channel/{CHANNEL_ID}">')

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append({"url": url, "headers": headers, "json": json})
        text = __import__("json").dumps(GEMINI_RESULT, ensure_ascii=False)
        return FakeResponse(payload={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def _service(tmp_path, **overrides):
    settings = YouTubeBroadcastSettings(
        enabled=True,
        channels=["@testchannel"],
        gemini_api_key="test-key",
        cache_dir=str(tmp_path),
        **overrides,
    )
    return YouTubeBroadcastService(settings=settings, session=FakeSession(), now=NOW)


def test_collect_today_analyses_only_new_regular_videos(tmp_path):
    service = _service(tmp_path)
    cache = service.collect_today()

    videos = cache["videos"]
    assert videos["vidNew00001"]["status"] == "ok"
    assert videos["vidLive0001"]["status"] == "skipped"
    assert videos["vidLive0001"]["reason"] == "live_now"
    assert "vidShort001" not in videos and "vidOld00001" not in videos
    assert cache["date"] == "2026-12-09"

    post = service.session.posts[0]
    assert post["headers"]["x-goog-api-key"] == "test-key"
    part = post["json"]["contents"][0]["parts"][0]
    assert part["file_data"]["file_uri"] == "https://www.youtube.com/watch?v=vidNew00001"
    # 90-minute video is clipped to the 60-minute default and counted as 60 minutes.
    assert part["video_metadata"]["end_offset"] == "3600s"
    assert cache["used_seconds"] == 3600
    assert (tmp_path / "2026-12-09.json").exists()


def test_second_collect_reuses_cache_without_new_gemini_calls(tmp_path):
    service = _service(tmp_path)
    service.collect_today()
    service.collect_today()
    assert len(service.session.posts) == 1


def test_daily_minute_cap_stops_analysis(tmp_path):
    service = _service(tmp_path, daily_minutes_cap=30)
    cache = service.collect_today()
    assert "vidNew00001" not in cache["videos"] or cache["videos"]["vidNew00001"]["status"] != "ok"
    assert service.session.posts == []


def test_dry_run_does_not_call_gemini_or_write(tmp_path):
    service = _service(tmp_path)
    cache = service.collect_today(dry_run=True)
    assert cache["videos"]["vidNew00001"]["status"] == "dry_run"
    assert service.session.posts == []
    assert not (tmp_path / "2026-12-09.json").exists()


def test_context_for_stock_matches_code_and_name(tmp_path):
    service = _service(tmp_path)
    text = service.get_context_for_stock("005930", "삼성전자")
    assert "방송 의견 (참고)" in text
    assert "HBM 수주" in text
    assert "코스피 박스권" in text

    other = service.get_context_for_stock("000660", "SK하이닉스")
    assert "직접 언급은 없었습니다" in other
    assert "HBM" not in other


def test_disabled_service_returns_none(tmp_path):
    service = _service(tmp_path)
    service.settings.enabled = False
    assert service.get_context_for_stock("005930", "삼성전자") is None
    assert service.session.posts == []


def test_gemini_error_is_fail_open(tmp_path):
    service = _service(tmp_path)

    def broken_post(*args, **kwargs):
        return FakeResponse(text="quota", status_code=429)

    service.session.post = broken_post
    cache = service.collect_today()
    assert cache["videos"]["vidNew00001"]["status"] == "error"
    assert service.get_context_for_stock("005930", "삼성전자") is None


@pytest.mark.parametrize(
    "html,reason",
    [
        ('"playabilityStatus":{"status":"LOGIN_REQUIRED"}', "login_required"),
        ('"playabilityStatus":{"status":"LIVE_STREAM_OFFLINE"}', "upcoming_live"),
        ('"playabilityStatus":{"status":"OK"},"isMembersOnly":true', "members_only"),
        ('"playabilityStatus":{"status":"OK"},"isUnlisted":true', "unlisted"),
        ('"playabilityStatus":{"status":"OK"},"lengthSeconds":"600"', None),
    ],
)
def test_parse_watch_page(html, reason):
    assert parse_watch_page(html).skip_reason == reason


def test_parse_gemini_json_handles_code_fence():
    payload = {"candidates": [{"content": {"parts": [{"text": "```json\n" + json.dumps(GEMINI_RESULT) + "\n```"}]}}]}
    assert parse_gemini_json(payload)["overall_stance"] == "bullish"


def test_stock_matches_variants():
    assert stock_matches({"name": "삼성전자", "code": "005930"}, "005930.KS", "")
    assert stock_matches({"name": "삼성 전자", "code": ""}, "005930.KS", "삼성전자")
    assert not stock_matches({"name": "삼성전자우", "code": ""}, "005935.KS", "삼성전자")
    assert not stock_matches({"name": "카카오뱅크", "code": ""}, "035720.KS", "카카오")
    assert not stock_matches({"name": "카카오", "code": ""}, "005930", "삼성전자")
    assert stock_matches({"name": "Apple", "code": "AAPL"}, "AAPL", "苹果")
