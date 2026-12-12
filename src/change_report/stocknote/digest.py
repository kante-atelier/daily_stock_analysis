# -*- coding: utf-8 -*-
"""Shorten a finished note for reading: which sentences to show, and what belongs under each one.

Runs on a note whose verdicts are already locked and changes none of them. The result goes under
``note["digest"]``; a layout that knows it shows the short edition, and the full note stays in the JSON.

* Stock sentences are shown word for word or not at all. Only a long filing excerpt is rewritten as one line.
* News and programme remarks sit under a sentence as references, never as grounds for the verdict.
* Every number written by the AI must be in the material it was given; otherwise the line is dropped.
* Picks are ordered by how well their claims check out, not by how much they might rise.

Not called from the evening run yet.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..broadcast import CHECK_SCHEMA, CHECK_SYSTEM, OLD_VERDICTS, parse_check, unsupported_numbers
from ..llm import LLMError
from . import outlook

logger = logging.getLogger(__name__)

TERMS_PATH = Path(__file__).with_name("digest_terms_ko.json")
SECTIONS = {"changes": 2, "hypotheses": 1, "risks": 1, "counterpoints": 1, "invalidation": 1}  # one page per stock
LONG_SENTENCE = 180
MAX_EVIDENCE = 2
MAX_POINTS = 3
MAX_SECTOR_CHECKS = 3
REF = re.compile(r"\[(E\d+)\]")
# Words every reader of this note already knows.
EASY_TERMS = {"정규장", "넥스트레이드", "애프터마켓", "종가", "시가", "코스피", "가격지수", "공시", "정정공시", "기준금리",
              "국고채 3년 금리", "원/달러 환율", "거래량", "MTS", "HTS"}

STOCK_SYSTEM = """당신은 멀린의 편집자입니다. 이미 끝난 종목 분석을 아이패드 한 쪽에 읽히도록 추립니다. 분석을 고치거나 새로 판단하지 않습니다.

입력: 종목별 문장(S번호)과 오늘의 뉴스·유튜브 자료(M번호).

keep: 남길 문장 번호.
- 달라진 사실은 최대 2개, 해석·틀릴 위험·버려야 할 때는 각각 1개.
- 그 회사에만 해당하는 내용, 새로 나온 자료, 구체적인 내용을 먼저 고릅니다.
- 어느 종목에나 똑같이 할 수 있는 말, 같은 뜻을 되풀이한 문장은 뺍니다. 종가와 등락률은 쪽 머리에 있으니 그것만 적은 문장은 고르지 않습니다.
evidence: 남긴 문장 아래에 붙일 자료. 문장 하나에 최대 2개.
- 그 문장이 말하는 바로 그 일(같은 제품·업종·사건)을 다룬 자료만 붙입니다. 조금이라도 억지스러우면 붙이지 않습니다. 없는 종목은 빈 배열입니다.
- 문장을 뒷받침하는 자료만 찾지 말고, 문장과 어긋나는 자료가 있으면 그것도 붙입니다.
- stance는 "뒷받침", "반대", "배경" 중 하나입니다. "반대"는 자료의 내용이 문장의 결론과 맞부딪칠 때만 씁니다. 문장이 모른다고 한 까닭을 설명하는 자료는 "배경"입니다.
- line은 자료가 말한 내용을 38자 안팎의 한 문장(~습니다)으로 옮긴 것입니다. 자료에 없는 내용과 숫자는 쓰지 않습니다. 따옴표로 인용하지 않습니다.
- 그날 주가가 몇 % 움직였다는 자료는 붙이지 않습니다.
short: "(긴 문장)" 표시가 있는 문장을 남길 때만, 그 문장을 70자 안팎의 쉬운 한 문장으로 줄입니다. 숫자와 단위는 원문 그대로 쓰고(예: 44,600백만 원), [E번호]를 문장 끝에 남깁니다."""

STOCK_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "keep": {"type": "array", "items": {"type": "string"}},
        "evidence": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "sentence": {"type": "string"}, "material": {"type": "string"},
                "stance": {"type": "string", "enum": ["뒷받침", "반대", "배경"]}, "line": {"type": "string"},
            },
            "required": ["sentence", "material", "stance", "line"], "additionalProperties": False}},
        "short": {"type": "array", "items": {
            "type": "object", "properties": {"sentence": {"type": "string"}, "text": {"type": "string"}},
            "required": ["sentence", "text"], "additionalProperties": False}},
    },
    "required": ["keep", "evidence", "short"],
    "additionalProperties": False,
}

VIDEO_SYSTEM = """당신은 멀린의 편집자입니다. 오늘 주식 방송 정리본을 더 짧게 추립니다. 자세한 내용은 독자가 시각 링크로 영상을 봅니다.

programs: 방송마다 하나씩.
- headline: 그 방송 전체의 결론을 60자 안팎의 한 문장으로. 따옴표로 인용하지 않습니다. points에 고른 주장을 그대로 되풀이하지 않습니다.
- points: 남길 주장의 번호(V번호)를 중요한 순서로 최대 3개.
topics: 서로 다른 방송이 정말로 같은 질문에 답한 경우만, 최대 2개.
- 같은 질문이란 "코스피가 더 내릴까"처럼 한 문장으로 적을 수 있고 두 방송이 모두 그 답을 말한 것입니다.
- 주제만 비슷하거나 한쪽이 다른 이야기를 했으면 넣지 않습니다. 하나도 없으면 빈 배열입니다. 억지로 만들지 않습니다.
- views에는 방송마다 근거가 된 번호(V번호)와, 그 답을 40자 안팎으로 적습니다. 사람 이름은 따로 실으므로 적지 않습니다. 그 사람이 하지 않은 풀이를 보태지 않습니다.
정리본에 없는 내용과 숫자는 쓰지 않습니다. 출연자 의견을 사실처럼 쓰지 않습니다."""

VIDEO_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "programs": {"type": "array", "items": {
            "type": "object",
            "properties": {"program": {"type": "string"}, "headline": {"type": "string"}, "points": {"type": "array", "items": {"type": "string"}}},
            "required": ["program", "headline", "points"], "additionalProperties": False}},
        "topics": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "views": {"type": "array", "items": {
                    "type": "object", "properties": {"point": {"type": "string"}, "answer": {"type": "string"}},
                    "required": ["point", "answer"], "additionalProperties": False}},
            },
            "required": ["question", "views"], "additionalProperties": False}},
    },
    "required": ["programs", "topics"],
    "additionalProperties": False,
}


def _eok(text: str) -> str:
    """"44,600백만 원" -> "446억 원" (only when it divides evenly)."""
    def change(match: "re.Match[str]") -> str:
        value = int(match.group(1).replace(",", ""))
        return f"{value // 100:,}억 원" if value % 100 == 0 else match.group(0)
    return re.sub(r"(\d[\d,]*)\s*백만\s*원", change, text)


def _materials(note: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """Everything that may be put under a sentence: id -> kind, text, label, link, time."""
    found: List[Dict[str, str]] = []
    for item in (note.get("news") or {}).get("items") or []:
        found.append({"kind": "news", "text": " ".join([item["title"]] + list(item.get("summary") or [])),
                      "label": item["outlet"], "link": item["url"], "time": ""})
    digest = note.get("broadcast") or {}
    seen = set()

    def said(item: Dict[str, Any], text: str, label: str) -> None:
        if item.get("link") and item["link"] not in seen:
            seen.add(item["link"])
            found.append({"kind": "youtube", "text": text, "label": label, "link": item["link"], "time": item.get("time", "")})

    for mentions in (digest.get("holdings") or {}).values():
        for m in mentions:
            said(m, f"{m['name']}: {m.get('summary', '')} 근거: {m.get('basis', '')}", m["speaker"])
    for program in digest.get("programs") or []:
        for claim in program.get("claims") or []:
            said(claim, f"{claim['claim']} 근거: {claim.get('basis', '')}", claim["speaker"])
        for chart in program.get("charts") or []:
            said(chart, f"화면 자료: {chart['what']}", program["program"])
    for pick in (digest.get("picks") or {}).get("today") or []:
        said(pick, f"{pick['name']}: {pick['claim']} 근거: {pick.get('basis', '')}", pick["speaker"])
    return {f"M{i}": item for i, item in enumerate(found, 1)}


def _plain_change(stock: Dict[str, Any], market: set, text: str) -> bool:
    """A "what changed" sentence that only repeats the page header or page 1."""
    refs = set(REF.findall(text))
    head = {c["id"] for c in stock["cards"] if re.search(r"종가|전일 대비 등락률", c["label"])}
    return bool(refs) and (refs <= market or refs <= head)


def stock_digest(note: Dict[str, Any], stock: Dict[str, Any], materials: Dict[str, Dict[str, str]],
                 llm: Any, model: str, ledger: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    market = {card["id"] for card in note["market"]["cards"]}
    sentences: Dict[str, Dict[str, str]] = {}
    for key in SECTIONS:
        for item in stock.get(key) or []:
            if key == "changes" and _plain_change(stock, market, item["text"]):
                continue
            sentences[f"S{len(sentences) + 1}"] = {"key": key, "text": item["text"]}
    if not sentences:
        return {}
    names = {"changes": "달라진 사실", "hypotheses": "해석", "risks": "틀릴 위험", "counterpoints": "반대 근거", "invalidation": "버려야 할 때"}
    user = (f"종목: {stock['name']}\n\n[문장]\n"
            + "\n".join(f"{sid} ({names[s['key']]}){'(긴 문장)' if len(s['text']) > LONG_SENTENCE else ''} {s['text']}" for sid, s in sentences.items())
            + "\n\n[자료]\n" + "\n".join(f"{mid} ({'뉴스' if m['kind'] == 'news' else '유튜브'}) {m['text']}" for mid, m in materials.items()))
    picked: Dict[str, Any] = {"keep": [], "evidence": [], "short": []}
    try:
        result = llm.complete_json(role="digest_stock", model=model, system=STOCK_SYSTEM, user=user, schema=STOCK_SCHEMA)
        picked = result.data
        if ledger is not None:
            ledger.add("digest_stock", stock["code"], result)
    except LLMError as exc:
        logger.warning("Note digest failed for %s: %s", stock["code"], exc)
    keep = {sid for sid in picked["keep"] if sid in sentences}
    out: Dict[str, List[Dict[str, Any]]] = {}
    used = set()
    for key, limit in SECTIONS.items():
        ids = [sid for sid, s in sentences.items() if s["key"] == key]
        chosen = [sid for sid in ids if sid in keep] or (ids[:1] if key in ("risks", "invalidation") or not keep else [])
        rows = []
        for sid in chosen[:limit]:
            text = sentences[sid]["text"]
            if len(text) > LONG_SENTENCE:
                for item in picked["short"]:
                    line = item["text"].strip()
                    if item["sentence"] == sid and REF.findall(line) and set(REF.findall(line)) <= set(REF.findall(text)) \
                            and not unsupported_numbers(REF.sub("", line), text):
                        text = _eok(line)
            row: Dict[str, Any] = {"text": re.sub(r"^가설입니다\.\s*", "", text), "evidence": []}
            for item in picked["evidence"]:
                material = materials.get(item["material"])
                if item["sentence"] != sid or material is None or item["material"] in used or len(row["evidence"]) >= MAX_EVIDENCE:
                    continue
                if unsupported_numbers(item["line"], material["text"]):
                    logger.info("Dropped a reference line with an unknown number")
                    continue
                used.add(item["material"])
                row["evidence"].append({"kind": material["kind"], "stance": item["stance"], "line": item["line"].strip(),
                                        "label": material["label"], "link": material["link"], "time": material["time"]})
            rows.append(row)
        if rows:
            out[key] = rows
    return out


def video_digest(note: Dict[str, Any], llm: Any, model: str, ledger: Any = None) -> Dict[str, Any]:
    programs = (note.get("broadcast") or {}).get("programs") or []
    points: Dict[str, Dict[str, Any]] = {}
    lines = []
    for program in programs:
        lines.append(f"\n[{program['program']}]\n전망: " + " / ".join(program.get("outlook") or []))
        for claim in program.get("claims") or []:
            pid = f"V{len(points) + 1}"
            points[pid] = {**claim, "program": program["program"]}
            lines.append(f"{pid} {claim['speaker']}: {claim['claim']} 근거: {claim.get('basis', '')} 조건: {claim.get('condition', '')}")
    if not points:
        return {"programs": [], "topics": []}
    source = "\n".join(lines)
    data: Dict[str, Any] = {"programs": [], "topics": []}
    try:
        result = llm.complete_json(role="digest_video", model=model, system=VIDEO_SYSTEM, user=source, schema=VIDEO_SCHEMA)
        data = result.data
        if ledger is not None:
            ledger.add("digest_video", "broadcast", result)
    except LLMError as exc:
        logger.warning("Programme digest failed: %s", exc)
    by_name = {item["program"]: item for item in data["programs"]}
    out = []
    for program in programs:
        mine = [pid for pid, point in points.items() if point["program"] == program["program"]]
        item = by_name.get(program["program"], {})
        chosen = [pid for pid in dict.fromkeys(item.get("points", [])) if pid in mine] or mine
        headline = item.get("headline", "")
        if not headline or unsupported_numbers(headline, source):
            headline = (program.get("outlook") or [""])[0]
        out.append({"program": program["program"], "headline": headline, "points": [points[pid] for pid in chosen[:MAX_POINTS]]})
    topics = []
    for topic in data["topics"][:2]:
        views = [{"program": points[v["point"]]["program"], "speaker": points[v["point"]]["speaker"], "answer": v["answer"],
                  "time": points[v["point"]].get("time", ""), "link": points[v["point"]].get("link", "")}
                 for v in topic["views"] if v["point"] in points and not unsupported_numbers(v["answer"], source)]
        if len({view["program"] for view in views}) >= 2 and not unsupported_numbers(topic["question"], source):
            topics.append({"question": topic["question"], "views": views})
    return {"programs": out, "topics": topics}


def check_sectors(note: Dict[str, Any], desk: Any, llm: Any, model: str, ledger: Any = None) -> Dict[int, Dict[str, Any]]:
    """The AI check for sector picks: prices of the companies named, our own statistics, today's news."""
    trade_date = date.fromisoformat(note["trade_date"])
    picks = (note["broadcast"].get("picks") or {}).get("today") or []
    cards = {card["label"]: card for stock in note["stocks"] for card in stock["tracking"].get("cards") or []}
    index = desk._closes("KS11", trade_date)
    out: Dict[int, Dict[str, Any]] = {}
    for number, pick in enumerate(picks):
        if pick["kind"] != "sector" or len(out) >= MAX_SECTOR_CHECKS:
            continue
        facts = []
        for word in re.split(r"[,·\s]+", f"{pick['basis']} {pick['claim']}"):
            code = desk._code(word, "") if len(word) >= 3 else ""
            closes = desk._closes(code, trade_date) if code else []
            if len(closes) > 20 and closes[-1][0] == note["trade_date"]:
                facts.append(f"{word} 전일 대비 {(closes[-1][1] / closes[-2][1] - 1) * 100:+.1f}%, 최근 20거래일 {(closes[-1][1] / closes[-21][1] - 1) * 100:+.1f}%")
        if facts and len(index) > 20:
            facts.append(f"코스피 전일 대비 {(index[-1][1] / index[-2][1] - 1) * 100:+.1f}%, 최근 20거래일 {(index[-1][1] / index[-21][1] - 1) * 100:+.1f}%")
        facts += [f"{label} {card['value']} ({card['as_of']})" for label, card in cards.items() if pick["name"] in label]
        for item in (note.get("news") or {}).get("items") or []:
            text = " ".join([item["title"]] + list(item.get("summary") or []))
            if pick["name"] in text:
                facts.append(f"오늘 기사({item['outlet']}): {text[:300]}")
        base = {"claims": [], "lines": [], "watch": "", "facts": [], "date": note["trade_date"], "verdict": "확인 못 함"}
        if not facts:
            out[number] = {**base, "note": "맞춰 볼 자료가 아직 없습니다."}
            continue
        numbered = [f"F{i}. {fact}" for i, fact in enumerate(facts, 1)]
        source = "\n".join(numbered)
        user = (f"업종: {pick['name']}\n방송 주장({pick['program']}, {pick['speaker']}): {pick['claim']}\n방송이 든 근거: {pick['basis'] or '없음'}\n"
                f"조건: {pick['condition'] or '없음'}\n\n자료:\n{source}")
        try:
            result = llm.complete_json(role="broadcast_check", model=model, system=CHECK_SYSTEM, user=user, schema=CHECK_SCHEMA)
        except LLMError:
            continue
        if ledger is not None:
            ledger.add("broadcast", pick["name"], result)
        out[number] = {**base, **parse_check(result.data, numbered, pick)}
    return out


def rank_picks(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Best-supported first: the check result, then figures given, then programmes agreeing, then a stated condition."""
    order = {"확인": 0, "일부 확인": 1, "확인 못 함": 2, "반대 자료 있음": 3}
    programs: Dict[str, set] = {}
    for pick in picks:
        programs.setdefault(pick["code"] or pick["name"], set()).add(pick["program"])
    rows = []
    for number, pick in enumerate(picks):
        verdict = (pick.get("check") or {}).get("verdict", "")
        verdict = OLD_VERDICTS.get(verdict, verdict)
        count = len(programs[pick["code"] or pick["name"]])
        why = [verdict or "AI 확인 전", "숫자 근거 있음" if pick["has_numbers"] else "숫자 근거 없음"]
        if count > 1:
            why.append(f"{count}개 방송이 꼽음")
        why.append("틀릴 조건을 말함" if pick["condition"] else "틀릴 조건을 말하지 않음")
        rows.append(((order.get(verdict, 2), not pick["has_numbers"], -count, not pick["condition"], number), {"pick": number, "why": why}))
    return [row for _, row in sorted(rows, key=lambda row: row[0])]


def load_terms(note: Dict[str, Any]) -> List[Dict[str, Any]]:
    from .glossary import GLOSSARY_PATH

    terms = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))
    terms = terms if isinstance(terms, list) else terms["terms"]
    terms = [{key: term[key] for key in ("term", "aliases", "short")} for term in terms if term["term"] not in EASY_TERMS]
    return terms + json.loads(TERMS_PATH.read_text(encoding="utf-8"))


def build(note: Dict[str, Any], llm: Any, model: str, desk: Any = None, ledger: Any = None) -> Dict[str, Any]:
    """The short edition of ``note``. Does not change ``note``."""
    materials = _materials(note)
    digest: Dict[str, Any] = {"stocks": {}, "terms": load_terms(note)}
    for stock in note["stocks"]:
        digest["stocks"][stock["code"]] = stock_digest(note, stock, materials, llm, model, ledger)
        view = outlook.opinion(note, stock, desk, llm, model, ledger)
        if view:
            digest["stocks"][stock["code"]]["opinion"] = view
    digest["youtube"] = video_digest(note, llm, model, ledger)
    picks = [dict(pick) for pick in ((note.get("broadcast") or {}).get("picks") or {}).get("today") or []]
    if desk is not None and picks:
        for number, check in check_sectors(note, desk, llm, model, ledger).items():
            picks[number]["check"] = check
    digest["picks"] = [{**picks[row["pick"]], "why": row["why"]} for row in rank_picks(picks)]
    return digest
