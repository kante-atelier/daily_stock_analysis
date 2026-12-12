# -*- coding: utf-8 -*-
"""Choose the few news stories worth reading out of the day's candidates.

Works on titles and feed descriptions only, before any article is fetched.

* AI: one call sees the whole list, joins articles on the same event and returns
  the important ones by number, most important first. It returns numbers and a
  short reason, so it can neither add a story nor rewrite a title.
* Titles with mostly the same words are joined by code as well, so a missed
  duplicate does not get through. Without a model, or when the call fails, this
  is the only step and the caller's own order decides.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..llm import LLMError

logger = logging.getLogger(__name__)

MIN_SHARED = 3
MIN_SHARE = 0.65
MAX_TITLES = 200
# The two parts of the news page, in page order.
MINE, MARKET = "내 종목", "주식시장"

PICK_SYSTEM = """당신은 멀린의 뉴스 편집자입니다. 바쁜 개인 투자자가 오늘 꼭 알아야 할 소식만 고릅니다. 많이 싣는 것보다 필요 없는 것을 빼는 일이 더 중요합니다.

두 갈래로 나눠 고릅니다. 각 갈래는 보통 2~3건입니다.
- 내 종목: 관심 종목의 실적·수주·제품·규제·수급, 또는 그 종목이 속한 업종의 수요·가격·수출처럼 회사 가치나 주가에 바로 닿는 소식.
- 주식시장: 관심 종목이 아니어도 지금 주식시장에서 가장 뜨겁고 중요한 소식. 지수를 크게 움직인 일과 그 까닭, 금리·환율 충격, 큰 정책 결정, 시장의 주도 업종이나 돈의 흐름이 바뀌는 일, 며칠 안에 시장을 바꿀 수 있는 예고된 일. 오늘 가장 큰 시장 소식은 빠뜨리지 않습니다.

빼는 것:
- 관심 종목이나 총수 이름이 나와도 주가와 상관없는 이야기 (총수 가족, 인증·수상, 봉사, 행사, 홍보, 재판·사건 중 실적에 영향이 작은 것)
- 이름만 비슷한 다른 회사의 소식, 관심 종목과 상관없는 작은 회사의 공시·증자
- 은행 상품·대출 안내, 지방자치단체 소식, 생활 정보, 칼럼, 시세표, 헤드라인 모음
- 개인 투자자 매매 순위, 자극적인 제목뿐인 기사
- 지난 호에 실은 소식의 되풀이 (새로 달라진 사실이 있을 때만 고름)

답하는 법:
- picks를 중요한 순서로 적고, section에 갈래 이름을 적습니다. 주어진 최대 건수를 넘기지 않습니다. 중요한 소식이 적으면 적게 고릅니다. 억지로 채우지 않습니다.
- article: 그 사건을 가장 충실히 다룬 기사 번호 하나. 같은 사건이면 [속보]나 장중 시황보다 장 마감 뒤 종합 기사를 고릅니다.
- same: 같은 사건을 전한 나머지 기사 번호 전부. 언론사나 표현이 달라도 같은 일이면 넣습니다.
- 같은 일을 두 번 고르지 않습니다. 시장 급락과 그 원인, 대표 종목의 급락은 한 사건입니다.
- why: 왜 중요한지 한 문장. 목록에 없는 내용이나 숫자를 쓰지 않습니다."""

PICK_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "picks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "section": {"type": "string", "enum": [MINE, MARKET]},
                    "article": {"type": "integer"},
                    "same": {"type": "array", "items": {"type": "integer"}},
                    "why": {"type": "string"},
                },
                "required": ["section", "article", "same", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["picks"],
    "additionalProperties": False,
}


@dataclass
class Story:
    lead: int  # index of the article to show
    others: List[int] = field(default_factory=list)  # same event, not shown
    why: str = ""
    section: str = ""


def title_words(title: str) -> List[str]:
    text = re.sub(r"\[[^\]]*\]|\((?:종합\d*보?|\d보)\)", " ", title or "")
    return list(dict.fromkeys(word for word in re.findall(r"[0-9A-Za-z가-힣.%]+", text) if len(word) > 1))


def _same_word(a: str, b: str) -> bool:
    """Equal, or one is the other plus a short ending (아크부대 / 아크부대로). Numbers must be equal."""
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 3 and not re.search(r"\d", short) and long.startswith(short) and len(long) - len(short) <= 2


def same_title(a: str, b: str) -> bool:
    short, long = sorted((title_words(a), title_words(b)), key=len)
    shared = sum(any(_same_word(word, other) for other in long) for word in short)
    return shared >= MIN_SHARED and shared / len(short) >= MIN_SHARE


def group_titles(titles: Sequence[str]) -> List[List[int]]:
    """Every index once, grouped by shared title words, in input order."""
    parent = list(range(len(titles)))

    def root(index: int) -> int:
        while parent[index] != index:
            index = parent[index]
        return index

    for i in range(len(titles)):
        for j in range(i):
            if root(i) != root(j) and same_title(titles[i], titles[j]):
                low, high = sorted((root(i), root(j)))
                parent[high] = low
    stories: Dict[int, List[int]] = {}
    for index in range(len(titles)):
        stories.setdefault(root(index), []).append(index)
    return list(stories.values())


def pick_stories(entries: Sequence[Tuple[str, str]], limit: int, names: Sequence[str], llm: Any, model: str,
                 ledger: Any = None, carried: Sequence[str] = ()) -> Optional[List[Story]]:
    """``entries`` are (title, description). ``carried``: titles of the last note.

    Returns the AI's stories, most important first, or None when it failed.
    """
    entries = list(entries)[:MAX_TITLES]
    lines = [f"{number}. {title}" + (f" — {' '.join(text.split())[:100]}" if text else "")
             for number, (title, text) in enumerate(entries, 1)]
    user = f"관심 종목: {', '.join(names)}\n최대 {limit}건\n\n"
    if carried:
        user += "[지난 호에 실은 소식]\n" + "\n".join(f"- {title}" for title in carried) + "\n\n"
    user += "[오늘 기사 목록]\n" + "\n".join(lines)
    try:
        result = llm.complete_json(role="news_picks", model=model, system=PICK_SYSTEM, user=user, schema=PICK_SCHEMA)
    except LLMError as exc:
        logger.warning("News selection by AI failed, using the rules: %s", exc.kind)
        return None
    if ledger is not None:
        ledger.add("news_picks", "news", result)
    group_of = {index: group for group in group_titles([title for title, _ in entries]) for index in group}
    stories: List[Story] = []
    used = set()
    for pick in result.data.get("picks") or []:
        lead = pick.get("article", 0) - 1
        if not 0 <= lead < len(entries) or lead in used:
            continue
        same = {number - 1 for number in pick.get("same") or [] if 0 < number <= len(entries)}
        same |= set(group_of[lead])
        others = sorted(same - used - {lead})
        used.update(others, [lead])
        stories.append(Story(lead, others, str(pick.get("why") or "").strip(),
                             pick.get("section") if pick.get("section") in (MINE, MARKET) else MARKET))
    if not stories:
        logger.warning("News selection by AI named no usable article, using the rules")
        return None
    return stories[:limit]
