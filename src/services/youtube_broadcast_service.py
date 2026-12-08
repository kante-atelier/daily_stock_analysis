# -*- coding: utf-8 -*-
"""Daily YouTube stock-broadcast analysis (fork feature).

Finds today's new public videos from a configurable list of YouTube channels
(via the key-free channel RSS feed), sends each video URL straight to the
Gemini API (video understanding: audio + sampled frames, no transcript needed)
and turns the result into a Korean "방송 의견 (참고)" evidence block that the
analysis pipeline appends to ``news_context``.

Design notes
------------
* Fail-open: any error here only logs and returns ``None``; stock analysis
  never fails because of this feature.
* Each video is analysed at most once per day. Results are cached in
  ``YOUTUBE_CACHE_DIR/<date>.json`` so per-stock lookups reuse them.
* Gemini free tier allows up to 8h of YouTube video per day. A daily minute
  cap (default 240) plus a per-video clip length (default 60 min) keep usage
  well under that. Low media resolution and a low frame rate keep token usage
  small enough for free-tier per-minute token limits.
* Live/upcoming streams, members-only, private and unlisted videos are skipped.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.etree import ElementTree as ET

import requests

try:  # Python 3.9+
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore

logger = logging.getLogger(__name__)

_RSS_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
_WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
_GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_CHANNEL_ID_RE = re.compile(r"^UC[0-9A-Za-z_-]{22}$")
_HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}
# Skip the EU cookie-consent interstitial so the watch page carries metadata.
_HTTP_COOKIES = {"CONSENT": "YES+cb", "SOCS": "CAI"}
_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
_CACHE_LOCK = threading.Lock()

_ANALYSIS_PROMPT = """당신은 한국 주식시장 전문 애널리스트입니다. 이 유튜브 주식 방송 영상을 보고(음성과 화면 모두) 아래 내용을 한국어로 정리하세요.
- 방송에서 언급된 종목: 종목명, 알 수 있으면 종목코드(한국 6자리 또는 미국 티커), 출연자의 견해(bullish=매수/긍정, bearish=매도/부정, neutral=중립), 그렇게 본 근거, 화면에 나온 차트·자료 설명
- 시장 전반 전망(지수, 업종, 금리·환율 등)
- 핵심 요점 3~5개
사실과 출연자 의견을 구분하고, 방송에서 나오지 않은 내용은 지어내지 마세요. 확실하지 않으면 비워 두세요.
반드시 아래 JSON 형식만 출력하세요:
{
  "summary": "영상 전체 요약 (3문장 이내)",
  "market_outlook": "시장 전반 전망",
  "overall_stance": "bullish|bearish|neutral",
  "key_points": ["..."],
  "stocks": [
    {"name": "종목명", "code": "005930 또는 티커, 모르면 빈 문자열", "stance": "bullish|bearish|neutral",
     "reasoning": "근거", "charts": "화면에 나온 차트·자료 설명, 없으면 빈 문자열"}
  ]
}"""

_STANCE_KO = {"bullish": "긍정(매수 관점)", "bearish": "부정(매도 관점)", "neutral": "중립"}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off", "n"}


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(str(os.getenv(name, "")).strip() or default))
    except ValueError:
        logger.warning("Invalid %s value, using default %s", name, default)
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).strip() or default)
    except ValueError:
        logger.warning("Invalid %s value, using default %s", name, default)
        return default


def _split_csv(raw: str) -> List[str]:
    return [part.strip() for part in re.split(r"[,\n]", raw or "") if part.strip()]


@dataclass
class YouTubeBroadcastSettings:
    """Settings read from environment variables (see .env.example)."""

    enabled: bool = False
    channels: List[str] = field(default_factory=list)
    gemini_api_key: str = ""
    model: str = "gemini-flash-latest"
    lookback_hours: int = 24
    max_videos_per_day: int = 10
    daily_minutes_cap: int = 240
    max_video_minutes: int = 60
    min_video_seconds: int = 120
    video_fps: float = 0.2
    timezone_name: str = "Asia/Seoul"
    cache_dir: str = "./data/youtube_broadcast"
    request_timeout: int = 600

    @classmethod
    def from_env(cls) -> "YouTubeBroadcastSettings":
        keys = _split_csv(os.getenv("YOUTUBE_GEMINI_API_KEY", "")) or _split_csv(
            os.getenv("GEMINI_API_KEYS", "")
        ) or _split_csv(os.getenv("GEMINI_API_KEY", ""))
        return cls(
            enabled=_env_bool("YOUTUBE_ANALYSIS_ENABLED", False),
            channels=_split_csv(os.getenv("YOUTUBE_CHANNELS", "")),
            gemini_api_key=keys[0] if keys else "",
            model=(os.getenv("YOUTUBE_GEMINI_MODEL") or "gemini-flash-latest").strip(),
            lookback_hours=_env_int("YOUTUBE_LOOKBACK_HOURS", 24, minimum=1),
            max_videos_per_day=_env_int("YOUTUBE_MAX_VIDEOS_PER_DAY", 10, minimum=1),
            # Gemini free tier: 8h (480 min) of YouTube video per day.
            daily_minutes_cap=min(_env_int("YOUTUBE_DAILY_MINUTES_CAP", 240, minimum=1), 480),
            max_video_minutes=_env_int("YOUTUBE_MAX_VIDEO_MINUTES", 60, minimum=1),
            min_video_seconds=_env_int("YOUTUBE_MIN_VIDEO_SECONDS", 120, minimum=0),
            video_fps=max(0.01, min(_env_float("YOUTUBE_VIDEO_FPS", 0.2), 1.0)),
            timezone_name=(os.getenv("YOUTUBE_TIMEZONE") or "Asia/Seoul").strip(),
            cache_dir=(os.getenv("YOUTUBE_CACHE_DIR") or "./data/youtube_broadcast").strip(),
            request_timeout=_env_int("YOUTUBE_GEMINI_TIMEOUT_SECONDS", 600, minimum=30),
        )


@dataclass
class VideoEntry:
    video_id: str
    title: str
    channel_name: str
    channel_id: str
    published_at: datetime
    url: str


@dataclass
class VideoMeta:
    length_seconds: Optional[int] = None
    skip_reason: Optional[str] = None


class YouTubeBroadcastService:
    """Collect and analyse today's stock broadcasts; expose per-stock context."""

    def __init__(
        self,
        settings: Optional[YouTubeBroadcastSettings] = None,
        session: Optional[requests.Session] = None,
        now: Optional[datetime] = None,
    ) -> None:
        self.settings = settings or YouTubeBroadcastSettings.from_env()
        self.session = session or requests.Session()
        self._now = now
        self._collected_day: Optional[str] = None

    # ------------------------------------------------------------------ basics
    @property
    def is_available(self) -> bool:
        return bool(self.settings.enabled and self.settings.channels and self.settings.gemini_api_key)

    def now(self) -> datetime:
        return self._now or datetime.now(timezone.utc)

    def _tz(self):
        if ZoneInfo is not None:
            try:
                return ZoneInfo(self.settings.timezone_name)
            except Exception:
                logger.warning("Unknown YOUTUBE_TIMEZONE %s, using UTC", self.settings.timezone_name)
        return timezone.utc

    def today_key(self) -> str:
        return self.now().astimezone(self._tz()).strftime("%Y-%m-%d")

    def _cache_path(self, day: Optional[str] = None) -> Path:
        return Path(self.settings.cache_dir) / f"{day or self.today_key()}.json"

    def load_cache(self, day: Optional[str] = None) -> Dict[str, Any]:
        path = self._cache_path(day)
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data.setdefault("videos", {})
                    data.setdefault("used_seconds", 0)
                    return data
            except Exception as exc:
                logger.warning("YouTube cache unreadable, starting fresh: %s", exc)
        return {"date": day or self.today_key(), "used_seconds": 0, "videos": {}}

    def _save_cache(self, data: Dict[str, Any], day: Optional[str] = None) -> None:
        path = self._cache_path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _get(self, url: str, timeout: int = 20) -> requests.Response:
        response = self.session.get(url, headers=_HTTP_HEADERS, cookies=_HTTP_COOKIES, timeout=timeout)
        response.raise_for_status()
        return response

    # ------------------------------------------------------------ discovery
    def resolve_channel_id(self, channel: str) -> Optional[str]:
        """Accept a UC... channel id, an @handle or a channel URL."""
        value = channel.strip()
        if not value:
            return None
        match = re.search(r"(UC[0-9A-Za-z_-]{22})", value)
        if match and ("/channel/" in value or _CHANNEL_ID_RE.match(value)):
            return match.group(1)
        if value.startswith("http"):
            url = value
        else:
            handle = value if value.startswith("@") else f"@{value}"
            url = f"https://www.youtube.com/{handle}"
        try:
            html = self._get(url).text
        except Exception as exc:
            logger.warning("YouTube channel lookup failed for %s: %s", value, exc)
            return None
        for pattern in (
            r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[0-9A-Za-z_-]{22})"',
            r'"externalId":"(UC[0-9A-Za-z_-]{22})"',
            r'"channelId":"(UC[0-9A-Za-z_-]{22})"',
        ):
            found = re.search(pattern, html)
            if found:
                return found.group(1)
        logger.warning("YouTube channel id not found for %s", value)
        return None

    def fetch_channel_videos(self, channel_id: str) -> List[VideoEntry]:
        xml_text = self._get(_RSS_URL.format(channel_id=channel_id)).content
        root = ET.fromstring(xml_text)
        channel_name = (root.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").strip()
        entries: List[VideoEntry] = []
        for node in root.findall("atom:entry", _ATOM_NS):
            video_id = (node.findtext("yt:videoId", default="", namespaces=_ATOM_NS) or "").strip()
            published_raw = (node.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()
            if not video_id or not published_raw:
                continue
            try:
                published = datetime.fromisoformat(published_raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            link = node.find("atom:link", _ATOM_NS)
            href = link.get("href") if link is not None else ""
            entries.append(
                VideoEntry(
                    video_id=video_id,
                    title=(node.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").strip(),
                    channel_name=channel_name,
                    channel_id=channel_id,
                    published_at=published,
                    url=href or _WATCH_URL.format(video_id=video_id),
                )
            )
        return entries

    def find_new_videos(self) -> List[VideoEntry]:
        since = self.now() - timedelta(hours=self.settings.lookback_hours)
        found: List[VideoEntry] = []
        for channel in self.settings.channels:
            channel_id = self.resolve_channel_id(channel)
            if not channel_id:
                continue
            try:
                videos = self.fetch_channel_videos(channel_id)
            except Exception as exc:
                logger.warning("YouTube RSS fetch failed for %s: %s", channel, exc)
                continue
            for video in videos:
                if video.published_at < since:
                    continue
                if "/shorts/" in video.url:
                    continue
                found.append(video)
        found.sort(key=lambda v: v.published_at, reverse=True)
        return found

    def fetch_video_meta(self, video_id: str) -> VideoMeta:
        """Read length and availability flags from the public watch page."""
        try:
            html = self._get(_WATCH_URL.format(video_id=video_id)).text
        except Exception as exc:
            logger.info("YouTube watch page unavailable for %s: %s", video_id, exc)
            return VideoMeta()
        return parse_watch_page(html)

    # ------------------------------------------------------------- analysis
    def analyze_video(self, video: VideoEntry, clip_seconds: Optional[int]) -> Dict[str, Any]:
        video_part: Dict[str, Any] = {"file_data": {"file_uri": _WATCH_URL.format(video_id=video.video_id)}}
        metadata: Dict[str, Any] = {"fps": self.settings.video_fps}
        if clip_seconds:
            metadata["start_offset"] = "0s"
            metadata["end_offset"] = f"{int(clip_seconds)}s"
        video_part["video_metadata"] = metadata
        body = {
            "contents": [{"role": "user", "parts": [video_part, {"text": _ANALYSIS_PROMPT}]}],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
                "mediaResolution": "MEDIA_RESOLUTION_LOW",
            },
        }
        response = self.session.post(
            _GEMINI_URL.format(model=self.settings.model),
            headers={"x-goog-api-key": self.settings.gemini_api_key, "Content-Type": "application/json"},
            json=body,
            timeout=self.settings.request_timeout,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"Gemini HTTP {response.status_code}: {response.text[:300]}")
        return parse_gemini_json(response.json())

    def collect_today(self, *, force: bool = False, dry_run: bool = False) -> Dict[str, Any]:
        """Analyse today's new videos within budget. Returns the day's cache."""
        day = self.today_key()
        with _CACHE_LOCK:
            cache = self.load_cache(day)
            if not self.is_available and not dry_run:
                logger.info("YouTube broadcast analysis disabled or not configured")
                return cache
            videos = self.find_new_videos()
            logger.info("YouTube broadcast: %d new videos found", len(videos))
            cap_seconds = self.settings.daily_minutes_cap * 60
            clip_limit = self.settings.max_video_minutes * 60
            analysed = sum(1 for v in cache["videos"].values() if v.get("status") == "ok")
            prev_day = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
            prev_videos = self.load_cache(prev_day).get("videos", {}) if self._cache_path(prev_day).exists() else {}
            for video in videos:
                existing = cache["videos"].get(video.video_id)
                previous = prev_videos.get(video.video_id)
                if not existing and previous and previous.get("status") in {"ok", "skipped"}:
                    # Already analysed in yesterday's run: reuse without spending budget.
                    cache["videos"][video.video_id] = dict(previous, reused_from=prev_day)
                    continue
                if existing and (existing.get("status") in {"ok", "skipped"} or not force):
                    continue
                if analysed >= self.settings.max_videos_per_day:
                    logger.info("YouTube broadcast: daily video limit reached")
                    break
                record: Dict[str, Any] = {
                    "video_id": video.video_id,
                    "title": video.title,
                    "channel": video.channel_name,
                    "url": video.url,
                    "published_at": video.published_at.isoformat(),
                }
                meta = self.fetch_video_meta(video.video_id)
                if meta.skip_reason:
                    record.update(status="skipped", reason=meta.skip_reason)
                    cache["videos"][video.video_id] = record
                    logger.info("YouTube broadcast: skip %s (%s)", video.video_id, meta.skip_reason)
                    continue
                if meta.length_seconds is not None and meta.length_seconds < self.settings.min_video_seconds:
                    record.update(status="skipped", reason="too_short")
                    cache["videos"][video.video_id] = record
                    continue
                cost = min(meta.length_seconds or clip_limit, clip_limit)
                if cache["used_seconds"] + cost > cap_seconds:
                    logger.info("YouTube broadcast: daily minute cap reached, stopping")
                    break
                if dry_run:
                    record.update(status="dry_run", planned_seconds=cost)
                    cache["videos"][video.video_id] = record
                    continue
                clip = clip_limit if (meta.length_seconds is None or meta.length_seconds > clip_limit) else None
                try:
                    result = self.analyze_video(video, clip)
                    record.update(status="ok", analysed_seconds=cost, clipped=bool(clip), analysis=result)
                    analysed += 1
                except Exception as exc:
                    record.update(status="error", reason=str(exc)[:300])
                    logger.warning("YouTube broadcast: Gemini analysis failed for %s: %s", video.video_id, exc)
                # Count the budget even on errors: Gemini may already have processed the video.
                cache["used_seconds"] = int(cache["used_seconds"]) + cost
                cache["videos"][video.video_id] = record
                self._save_cache(cache, day)
            if not dry_run:
                self._save_cache(cache, day)
                self._collected_day = day
            return cache

    def ensure_collected(self) -> Dict[str, Any]:
        """Collect once per process per day; later calls only read the cache."""
        day = self.today_key()
        if self._collected_day == day:
            return self.load_cache(day)
        return self.collect_today()

    # ------------------------------------------------------------- outputs
    def _ok_records(self, cache: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [v for v in cache.get("videos", {}).values() if v.get("status") == "ok" and v.get("analysis")]

    def build_daily_digest(self, cache: Optional[Dict[str, Any]] = None) -> str:
        cache = cache if cache is not None else self.load_cache()
        records = self._ok_records(cache)
        lines = [f"# 오늘의 주식 방송 요약 ({cache.get('date', self.today_key())})", ""]
        if not records:
            lines.append("분석된 방송이 없습니다.")
        for rec in records:
            analysis = rec["analysis"]
            lines.append(f"## {rec.get('channel', '')} | {rec.get('title', '')}")
            lines.append(f"- 링크: {rec.get('url', '')}")
            if rec.get("clipped"):
                lines.append(f"- 참고: 앞부분 {self.settings.max_video_minutes}분만 분석")
            stance = _STANCE_KO.get(str(analysis.get("overall_stance", "")).lower(), "")
            if stance:
                lines.append(f"- 전체 분위기: {stance}")
            if analysis.get("summary"):
                lines.append(f"- 요약: {analysis['summary']}")
            if analysis.get("market_outlook"):
                lines.append(f"- 시장 전망: {analysis['market_outlook']}")
            for point in analysis.get("key_points") or []:
                lines.append(f"  - {point}")
            stocks = analysis.get("stocks") or []
            if stocks:
                lines.append("- 언급 종목:")
                for stock in stocks:
                    lines.append("  - " + _format_stock_line(stock))
            lines.append("")
        skipped = [v for v in cache.get("videos", {}).values() if v.get("status") in {"skipped", "error"}]
        if skipped:
            lines.append("### 건너뛴 영상")
            for rec in skipped:
                lines.append(f"- {rec.get('channel', '')} | {rec.get('title', '')} ({rec.get('reason', '')})")
        return "\n".join(lines).strip() + "\n"

    def get_context_for_stock(self, code: str, stock_name: str, max_chars: int = 2500) -> Optional[str]:
        """Return the "방송 의견 (참고)" block for one stock, or None. Fail-open."""
        if not self.is_available:
            return None
        try:
            cache = self.ensure_collected()
            records = self._ok_records(cache)
            if not records:
                return None
            mentions: List[str] = []
            outlooks: List[str] = []
            for rec in records:
                analysis = rec["analysis"]
                source = f"{rec.get('channel', '')}「{rec.get('title', '')}」"
                if analysis.get("market_outlook"):
                    outlooks.append(f"- {source}: {analysis['market_outlook']}")
                for stock in analysis.get("stocks") or []:
                    if stock_matches(stock, code, stock_name):
                        mentions.append(f"- {source}: {_format_stock_line(stock)} ({rec.get('url', '')})")
            if not mentions and not outlooks:
                return None
            lines = [
                "## 방송 의견 (참고)",
                "아래는 오늘 유튜브 주식 방송 출연자들의 의견을 AI가 요약한 것입니다. "
                "검증된 사실이 아닌 참고용 의견이므로 다른 데이터와 교차 확인해서만 반영하세요.",
            ]
            if mentions:
                lines.append(f"### {stock_name}({code}) 언급")
                lines.extend(mentions)
            else:
                lines.append(f"오늘 방송에서 {stock_name}({code})에 대한 직접 언급은 없었습니다.")
            if outlooks:
                lines.append("### 시장 전반 전망")
                lines.extend(outlooks[:5])
            text = "\n".join(lines)
            return text[:max_chars]
        except Exception as exc:
            logger.warning("YouTube broadcast context failed (fail-open): %s", exc)
            return None


# ---------------------------------------------------------------- helpers
def parse_watch_page(html: str) -> VideoMeta:
    meta = VideoMeta()
    length = re.search(r'"lengthSeconds":"(\d+)"', html)
    if length:
        meta.length_seconds = int(length.group(1))
    status = re.search(r'"playabilityStatus":\{"status":"([A-Z_]+)"', html)
    if status and status.group(1) not in {"OK"}:
        if status.group(1) == "LIVE_STREAM_OFFLINE":
            meta.skip_reason = "upcoming_live"
        elif status.group(1) == "LOGIN_REQUIRED":
            meta.skip_reason = "login_required"
        else:
            meta.skip_reason = f"not_playable:{status.group(1).lower()}"
        return meta
    if '"isLiveNow":true' in html or '"isLive":true' in html:
        meta.skip_reason = "live_now"
    elif '"isUpcoming":true' in html:
        meta.skip_reason = "upcoming_live"
    elif '"isMembersOnly":true' in html or "MEMBERS_ONLY" in html:
        meta.skip_reason = "members_only"
    elif '"isUnlisted":true' in html:
        meta.skip_reason = "unlisted"
    elif '"isPrivate":true' in html:
        meta.skip_reason = "private"
    return meta


def parse_gemini_json(payload: Dict[str, Any]) -> Dict[str, Any]:
    candidates = payload.get("candidates") or []
    if not candidates:
        feedback = payload.get("promptFeedback") or {}
        raise RuntimeError(f"Gemini returned no candidates: {feedback}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise RuntimeError("Gemini response is not JSON")
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise RuntimeError("Gemini response JSON is not an object")
    stocks = data.get("stocks")
    data["stocks"] = [s for s in stocks if isinstance(s, dict)] if isinstance(stocks, list) else []
    points = data.get("key_points")
    data["key_points"] = [str(p) for p in points] if isinstance(points, list) else []
    return data


def _normalize_code(value: str) -> str:
    text = str(value or "").upper().strip()
    text = re.sub(r"^(KR|KS|KQ)[:.]?", "", text) if re.match(r"^(KR|KS|KQ)[:.]?\d{6}$", text) else text
    text = re.sub(r"\.(KS|KQ|KRX|US)$", "", text)
    return re.sub(r"[^0-9A-Z]", "", text)


def stock_matches(stock: Dict[str, Any], code: str, stock_name: str) -> bool:
    target_code = _normalize_code(code)
    mention_code = _normalize_code(str(stock.get("code") or ""))
    if target_code and mention_code and target_code == mention_code:
        return True
    name = re.sub(r"\s+", "", str(stock.get("name") or "")).lower()
    target_name = re.sub(r"\s+", "", str(stock_name or "")).lower()
    if not name or not target_name:
        return False
    # Exact name match only: substring matching would confuse e.g. 카카오 / 카카오뱅크
    # or 삼성전자 / 삼성전자우 (preferred shares).
    return name == target_name


def _format_stock_line(stock: Dict[str, Any]) -> str:
    name = str(stock.get("name") or "").strip()
    code = str(stock.get("code") or "").strip()
    stance = _STANCE_KO.get(str(stock.get("stance") or "").lower(), str(stock.get("stance") or ""))
    parts = [f"{name}({code})" if code else name]
    if stance:
        parts.append(f"[{stance}]")
    if stock.get("reasoning"):
        parts.append(f"근거: {stock['reasoning']}")
    if stock.get("charts"):
        parts.append(f"화면 자료: {stock['charts']}")
    return " ".join(parts)


_SERVICE_SINGLETON: Optional[YouTubeBroadcastService] = None


def get_youtube_broadcast_service() -> YouTubeBroadcastService:
    """Process-wide instance so all stocks in one run share the same results."""
    global _SERVICE_SINGLETON
    if _SERVICE_SINGLETON is None:
        _SERVICE_SINGLETON = YouTubeBroadcastService()
    return _SERVICE_SINGLETON
