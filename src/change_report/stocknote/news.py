# -*- coding: utf-8 -*-
"""Today's news for the market explanation in the note. Never used for a verdict.

Only outlets listed in the source registry as news sources are read:

* ``status`` 허용  -> titles and links from the outlet's own RSS may be shown
* ``body``   허용  -> the article page may also be fetched and summarized by AI

Anything else (금지, 미확인, not listed) is skipped. robots.txt is checked at run
time for every feed and article URL. The article text stays on the owner's
computer; the note carries only an AI summary, the outlet name and the link.

Numbers in a summary must appear in the article text itself; a sentence with a
number the article does not contain is dropped.
"""

from __future__ import annotations

import html
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterable, List, Optional
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

from ..llm import LLMError
from .sources import ALLOWED

logger = logging.getLogger(__name__)

USER_AGENT = "MerlinPersonalNoteBot/1.0 (personal, non-commercial; RSS reader)"
TIMEOUT = 15
MAX_ARTICLE_CHARS = 6000
MIN_PARAGRAPH = 40
# Lines that are site furniture, not article text (copyright notice, 한국경제 login banner).
BOILERPLATE_MARKERS = ("무단", "재배포", "로그인하고 더 다양한 뉴스 서비스")
MARKET_WORDS = (
    "코스피", "코스닥", "증시", "주가", "외국인", "기관", "환율", "금리", "반도체", "유가", "공매도",
    "실적", "영업이익", "수출", "한국은행", "연준", "FOMC", "배당", "IPO", "상장",
)
NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

SUMMARY_SYSTEM = """당신은 멀린의 기사 요약 담당입니다. 주어진 기사 한 편만 읽고, 개인 투자자가 그날 시장을 이해하도록 핵심을 정리합니다.

- 기사에 있는 내용만 씁니다. 기억이나 다른 자료를 보태지 않습니다.
- 사실과 기사 속 누군가의 의견·전망을 구분합니다. 의견은 "기사에 인용된 OO는 ~라고 봤습니다"처럼 누구의 말인지 밝힙니다.
- 숫자는 기사에 나온 그대로만 씁니다. 계산하거나 반올림하지 않습니다.
- 요약 문장은 세 개 이하, 각 문장은 짧게. 기사 문장을 길게 그대로 옮기지 않습니다.
- 문장 순서: 첫 문장은 무슨 일이 있었는지, 둘째는 그 뜻(배경·의미), 셋째는 투자자에게 왜 중요한지. 기사에 없으면 그 문장은 쓰지 않습니다.
- stocks에는 기사가 직접 다룬 종목 이름만, 주어진 관심 종목 목록 안에서 고릅니다.
- category는 기사의 중심 주제 하나: 시장·거시(지수·환율·금리·수급), 업종·산업(업황·산업 동향), 정책·규제(정부·국회·금융당국), 해외(해외 시장·기업·원자재), 기업(개별 기업 소식)."""

SUMMARY_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "stocks": {"type": "array", "items": {"type": "string"}},
        "category": {"type": "string", "enum": ["시장·거시", "업종·산업", "정책·규제", "해외", "기업"]},
    },
    "required": ["summary", "stocks"],
    "additionalProperties": False,
}


@dataclass
class NewsItem:
    outlet: str
    title: str
    url: str
    published: str = ""
    summary: List[str] = field(default_factory=list)
    stocks: List[str] = field(default_factory=list)
    body_used: bool = False
    body_allowed: bool = False
    category: str = ""
    problems: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "outlet": self.outlet, "title": self.title, "url": self.url, "published": self.published,
            "summary": list(self.summary), "stocks": list(self.stocks), "body_used": self.body_used,
            "category": categorize(self.title, self.summary, self.stocks, self.category),
        }


# Sections of the news page, in order (Bloomberg "Five Things" / Axios style: few labelled groups).
MY_STOCKS = "내 종목"
CATEGORY_WORDS = (
    ("해외", ("미국", "뉴욕", "나스닥", "연준", "FOMC", "중국", "일본", "유럽", "엔비디아", "국제유가", "트럼프", "월가")),
    ("정책·규제", ("정부", "국회", "법안", "금융위", "금감원", "규제", "세액공제", "과세", "공정위", "산업부", "기재부")),
    ("업종·산업", ("반도체", "정유", "방산", "조선", "2차전지", "자동차", "바이오", "업황", "철강", "화학", "D램")),
)


def categorize(title: str, summary: List[str], stocks: List[str], suggested: str = "") -> str:
    """News section: held stocks first, then the AI's suggestion, then title words, else market."""
    if stocks:
        return MY_STOCKS
    if suggested in ("시장·거시", "업종·산업", "정책·규제", "해외"):
        return suggested
    text = " ".join([title] + list(summary))
    for category, words in CATEGORY_WORDS:
        if any(word in text for word in words):
            return category
    return "시장·거시"


def news_outlets(registry: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Registry entries that are news outlets whose RSS may be read."""
    outlets = []
    for name, entry in registry.items():
        if entry.get("kind") == "news" and entry.get("status") == ALLOWED and entry.get("rss"):
            outlets.append({"name": name, **entry})
    return outlets


def parse_feed(xml_text: str) -> List[Dict[str, str]]:
    """RSS 2.0 or Atom -> [{title, link, published, description}]."""
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError:
        return []
    items = []
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        fields: Dict[str, str] = {}
        for child in node:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "link" and child.get("href"):
                fields["link"] = child.get("href", "")
            elif name in ("title", "link", "pubDate", "published", "updated", "description", "summary"):
                fields.setdefault(name, (child.text or "").strip())
        items.append({
            "title": html.unescape(fields.get("title", "")),
            "link": fields.get("link", ""),
            "published": fields.get("pubDate") or fields.get("published") or fields.get("updated", ""),
            "description": _strip_tags(fields.get("description") or fields.get("summary", "")),
        })
    return items


# Korean feeds that omit the offset mean Korean time.
FEED_DEFAULT_TZ = timezone(timedelta(hours=9))


def _parse_time(text: str) -> Optional[datetime]:
    """Feed time as an aware datetime, or None. Never naive: callers compare with aware times."""
    if not text:
        return None
    parsed: Optional[datetime] = None
    # RFC 822 allows "+0900"; some feeds (매일경제) write "+09:00", which email.utils reads as naive.
    rfc = re.sub(r"([+-]\d{2}):(\d{2})\s*$", r"\1\2", text.strip())
    try:
        parsed = parsedate_to_datetime(rfc)
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=FEED_DEFAULT_TZ)
    return parsed


def _strip_tags(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text or "")
    text = re.sub(r"(?s)<br\s*/?>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(text)).strip()


def _inner_block(page: str, opening: "re.Match[str]") -> str:
    """Inner HTML of the element opened by ``opening``, up to its matching closing tag."""
    tag = opening.group(1).lower()
    depth, pos = 1, opening.end()
    pattern = re.compile(rf"(?is)<(/?){tag}\b[^>]*>")
    for found in pattern.finditer(page, pos):
        depth += -1 if found.group(1) else 1
        if depth == 0:
            return page[pos:found.start()]
    return page[pos:]


def extract_article_text(page: str, limit: int = MAX_ARTICLE_CHARS) -> str:
    """Main text of a news page: the article container if marked, else long paragraphs."""
    page = re.sub(r"(?is)<(script|style|noscript|header|footer|nav|aside|form|figure)[^>]*>.*?</\1>", " ", page or "")
    # The container's whole inner HTML, nested <div>s included (매일경제 puts a photo <div> first).
    candidates = [
        _inner_block(page, match)
        for match in re.finditer(
            r'(?is)<(article|div|section)[^>]*(?:itemprop="articleBody"|id="(?:article[-_]?(?:body|txt|view)?|articletxt|news[-_]?body|newsct_article)"|class="[^"]*(?:article[-_]?(?:body|txt|view)|news[-_]?body)[^"]*")[^>]*>',
            page,
        )
    ]
    if not candidates:
        candidates = re.findall(r"(?is)<article[^>]*>(.*?)</article>", page)
    source = max(candidates, key=len) if candidates else page
    paragraphs = re.split(r"(?:\n\s*){1,}|(?i:</p>|<br\s*/?>)", source)
    lines = [_strip_tags(part) for part in paragraphs]
    lines = [
        line for line in lines
        if len(line) >= MIN_PARAGRAPH and not any(marker in line for marker in BOILERPLATE_MARKERS)
    ]
    return "\n".join(lines)[:limit]


def numbers_in(text: str) -> List[str]:
    return [match.replace(",", "") for match in NUMBER_RE.findall(text or "")]


def unsupported_numbers(sentence: str, article: str) -> List[str]:
    """Numbers in a summary sentence that the article text does not contain."""
    known = set(numbers_in(article))
    return [number for number in numbers_in(sentence) if number not in known]


def is_relevant(title: str, description: str, names: Iterable[str]) -> bool:
    text = f"{title} {description}"
    return any(name and name in text for name in names) or any(word in text for word in MARKET_WORDS)


class RobotsCache:
    def __init__(self, http_get: Callable[..., Any], user_agent: str = USER_AGENT):
        self._get = http_get
        self._agent = user_agent
        self._parsers: Dict[str, Optional[RobotFileParser]] = {}

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._parsers:
            parser: Optional[RobotFileParser] = RobotFileParser()
            try:
                response = self._get(f"{origin}/robots.txt", headers={"User-Agent": self._agent}, timeout=TIMEOUT)
                if response.status_code == 200:
                    parser.parse(response.text.splitlines())
                elif response.status_code in (401, 403):
                    parser = None  # robots itself refused: treat the whole site as closed
                else:
                    parser.parse([])  # no robots file: nothing is disallowed
            except Exception as exc:
                logger.warning("robots.txt lookup failed for %s: %s", parts.netloc, type(exc).__name__)
                parser = None
            self._parsers[origin] = parser
        parser = self._parsers[origin]
        return bool(parser) and parser.can_fetch(self._agent, url)


class NewsDesk:
    def __init__(
        self,
        registry: Dict[str, Dict[str, Any]],
        llm: Any = None,
        model: str = "",
        ledger: Any = None,
        http_get: Optional[Callable[..., Any]] = None,
        max_articles: int = 12,
        keywords: Optional[Dict[str, List[str]]] = None,
    ):
        self.outlets = news_outlets(registry)
        # stock name -> tracking words (tracking_profile.json), e.g. S-Oil -> 정제마진, 두바이유
        self.keywords = {name: [word for word in words if word] for name, words in (keywords or {}).items()}
        self.llm = llm
        self.model = model
        self.ledger = ledger
        self._get = http_get or requests.get
        self.robots = RobotsCache(self._get)
        self.max_articles = max_articles
        self.notes: List[str] = []

    def _fetch(self, url: str) -> Optional[str]:
        if not self.robots.allows(url):
            self.notes.append(f"robots.txt가 막아 받지 않음: {urlsplit(url).netloc}")
            return None
        try:
            response = self._get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        except Exception as exc:
            logger.warning("News fetch failed for %s: %s", urlsplit(url).netloc, type(exc).__name__)
            return None
        if response.status_code != 200:
            logger.warning("News fetch for %s returned HTTP %s", urlsplit(url).netloc, response.status_code)
            return None
        if not response.encoding or response.encoding.lower() == "iso-8859-1":
            response.encoding = getattr(response, "apparent_encoding", None) or "utf-8"
        return response.text

    def _words(self, names: List[str]) -> List[str]:
        return list(names) + [word for name in names for word in self.keywords.get(name, [])]

    def tracked_stocks(self, text: str, names: List[str]) -> List[str]:
        """Stocks whose name or tracking words appear in the text."""
        return [name for name in names if any(word in text for word in [name] + self.keywords.get(name, []))]

    def headlines(self, since: datetime, until: datetime, names: List[str]) -> List[NewsItem]:
        """New, relevant items from every allowed outlet, newest first, without duplicates."""
        seen, found = set(), []
        words = self._words(names)
        for outlet in self.outlets:
            for feed_url in outlet["rss"]:
                text = self._fetch(feed_url)
                if text is None:
                    continue
                for entry in parse_feed(text):
                    published = _parse_time(entry["published"])
                    if published is None or not (since <= published <= until):
                        continue
                    if not entry["link"] or entry["link"] in seen:
                        continue
                    if not is_relevant(entry["title"], entry["description"], words):
                        continue
                    seen.add(entry["link"])
                    item = NewsItem(outlet=outlet["name"], title=entry["title"], url=entry["link"],
                                    published=published.isoformat(timespec="minutes"),
                                    body_allowed=outlet.get("body") == ALLOWED,
                                    stocks=self.tracked_stocks(f"{entry['title']} {entry['description']}", names))
                    found.append((published, item))
        found.sort(key=lambda pair: pair[0], reverse=True)
        # Stocks the owner holds come first, then the market.
        found.sort(key=lambda pair: not pair[1].stocks)
        return [item for _, item in found[: self.max_articles]]

    def summarize(self, item: NewsItem, names: List[str]) -> NewsItem:
        if not item.body_allowed or self.llm is None:
            return item
        page = self._fetch(item.url)
        article = extract_article_text(page) if page else ""
        if len(article) < MIN_PARAGRAPH * 3:
            item.problems.append("본문을 찾지 못해 제목만 실음")
            return item
        tracking = "; ".join(f"{name}({', '.join(self.keywords[name])})" for name in names if self.keywords.get(name))
        user = (f"관심 종목: {', '.join(names)}\n" + (f"종목별 추적 주제: {tracking}\n" if tracking else "")
                + f"기사 제목: {item.title}\n\n[기사 본문]\n{article}")
        try:
            result = self.llm.complete_json(role="news", model=self.model, system=SUMMARY_SYSTEM, user=user,
                                            schema=SUMMARY_SCHEMA)
        except LLMError as exc:
            logger.warning("News summary failed: %s", exc.kind)
            item.problems.append("요약 실패로 제목만 실음")
            return item
        if self.ledger is not None:
            self.ledger.add("news", "news", result)
        for sentence in (result.data.get("summary") or [])[:3]:
            sentence = str(sentence).strip()
            stray = unsupported_numbers(sentence, article)
            if stray:
                item.problems.append(f"기사에 없는 숫자({', '.join(stray)})가 있어 요약 문장을 뺌")
                continue
            if sentence:
                item.summary.append(sentence)
        item.category = str(result.data.get("category") or "")
        item.stocks = sorted(set(item.stocks) | {name for name in result.data.get("stocks") or [] if name in names},
                             key=names.index)
        item.body_used = bool(item.summary)
        return item

    def collect(self, since: datetime, until: datetime, names: List[str]) -> Dict[str, Any]:
        if not self.outlets:
            return {"status": "no_sources", "items": [], "notes": ["기사를 받아도 된다고 확인된 언론사가 아직 없음"]}
        items = [self.summarize(item, names) for item in self.headlines(since, until, names)]
        problems = [f"{item.outlet} 「{item.title}」: {problem}" for item in items for problem in item.problems]
        return {"status": "ok", "items": [item.to_dict() for item in items], "notes": self.notes + problems}
