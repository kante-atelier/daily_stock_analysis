# -*- coding: utf-8 -*-
"""Save the note to Notion: one child page under a parent page, with the PDF attached.

Uses the public API (file uploads up to 20 MB in one request). The local note
files stay the source of truth; Notion is the reading archive.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

API = "https://api.notion.com/v1"
NOTION_VERSION = "2026-03-11"
TIMEOUT = 30
MAX_TEXT = 1900  # rich text limit is 2000 characters per item
BLOCKS_PER_REQUEST = 90  # children limit is 100 per request; longer notes are appended in parts
MAX_PDF_BYTES = 5 * 1024 * 1024  # free-plan limit per uploaded file


def _text(content: str) -> List[Dict[str, Any]]:
    return [{"type": "text", "text": {"content": content[:MAX_TEXT]}}]


def _block(kind: str, content: str) -> Dict[str, Any]:
    return {"object": "block", "type": kind, kind: {"rich_text": _text(content)}}


def note_blocks(note: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Readable body text: the 1-minute summary and each stock's key lines."""
    if note.get("kind") == "weekly":
        blocks = [_block("heading_2", "지난주 돌아보기")]
        blocks += [_block("paragraph", line) for line in note.get("letter") or []]
        for item in note["review"]["stocks"]:
            change = "시세 없음" if item["week_return"] is None else f"{item['week_return']:+.1f}%"
            blocks.append(_block("bulleted_list_item", f"{item['name']}: 한 주 {change} · {item['verdict_end']} · {item['headline']}"))
        blocks.append(_block("paragraph", note["scorecard"]["summary"]))
        blocks.append(_block("heading_2", f"{note['preview']['label']} 일정"))
        blocks += [_block("bulleted_list_item", f"{row['day']} {row['event']} ({row['source']})")
                   for row in note["preview"]["calendar"]]
        blocks.append(_block("paragraph", note["disclaimer"]))
        return blocks
    blocks = [_block("heading_2", "오늘 한 장")]
    blocks += [_block("bulleted_list_item", line) for line in note["market"]["lines"]]
    for item in note["summary"]["verdicts"]:
        confidence = f" · 확신 {item['confidence']}" if item["confidence"] else ""
        blocks.append(_block("bulleted_list_item", f"{item['name']}: {item['verdict']}{confidence} · {item['status']}"))
    news = note.get("news", {}).get("items", [])
    if news:
        blocks.append(_block("heading_2", "오늘의 기사(AI 요약)"))
        for item in news:
            blocks.append(_block("bulleted_list_item", f"{item['title']} ({item['outlet']}) {item['url']}"))
            blocks += [_block("paragraph", line) for line in item["summary"]]
    for stock in note["stocks"]:
        blocks.append(_block("heading_3", f"{stock['name']} ({stock['code']})"))
        blocks += [_block("bulleted_list_item", item["text"]) for item in stock["changes"]]
        blocks += [_block("bulleted_list_item", f"위험: {item['text']}") for item in stock["risks"]]
    blocks.append(_block("paragraph", note["disclaimer"]))
    return blocks


class NotionArchive:
    def __init__(self, token: str, parent_page_id: str, http: Optional[Any] = None):
        self._token = token
        self._parent = parent_page_id
        self._http = http or requests

    @property
    def configured(self) -> bool:
        return bool(self._token and self._parent)

    def _headers(self, json_body: bool = True) -> Dict[str, str]:
        headers = {"Authorization": f"Bearer {self._token}", "Notion-Version": NOTION_VERSION}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _ok(self, response: Any, what: str) -> Optional[Dict[str, Any]]:
        if getattr(response, "status_code", 0) == 200:
            return response.json()
        # Never log headers: they carry the token.
        logger.error("Notion %s failed: HTTP %s", what, getattr(response, "status_code", "?"))
        return None

    def _upload(self, pdf_path: Path) -> Optional[str]:
        created = self._ok(self._http.post(
            f"{API}/file_uploads", headers=self._headers(),
            json={"filename": pdf_path.name, "content_type": "application/pdf"}, timeout=TIMEOUT,
        ), "file upload create")
        if not created:
            return None
        with pdf_path.open("rb") as handle:
            sent = self._ok(self._http.post(
                f"{API}/file_uploads/{created['id']}/send", headers=self._headers(json_body=False),
                files={"file": (pdf_path.name, handle, "application/pdf")}, timeout=TIMEOUT * 4,
            ), "file upload send")
        return created["id"] if sent and sent.get("status") == "uploaded" else None

    def save(self, note: Dict[str, Any], pdf_path: Optional[Path]) -> Optional[str]:
        """Create the page and return its id, or None on failure."""
        if not self.configured:
            return None
        try:
            return self._save(note, pdf_path)
        except Exception as exc:  # network errors must not stop the run
            logger.error("Notion save failed: %s", type(exc).__name__)
            return None

    def _save(self, note: Dict[str, Any], pdf_path: Optional[Path]) -> Optional[str]:
        title = f"{note.get('title') or '주식노트'} {note['trade_date']}({note['weekday']})"
        children = []
        if pdf_path is not None and Path(pdf_path).exists() and Path(pdf_path).stat().st_size > MAX_PDF_BYTES:
            logger.warning("PDF is over the Notion free-plan file limit; saving text only")
            pdf_path = None
        if pdf_path is not None and Path(pdf_path).exists():
            upload_id = self._upload(Path(pdf_path))
            if upload_id is None:
                return None
            children.append({"object": "block", "type": "pdf",
                             "pdf": {"type": "file_upload", "file_upload": {"id": upload_id}}})
        children += note_blocks(note)
        lock = note.get("lock", {}).get("hash", "")  # the weekly edition makes no verdict, so it has no lock
        children.append(_block("paragraph", f"보고서 번호 {note['report_id']}" + (f" · 판정 잠금 {lock[:16]}" if lock else "")))
        page = self._ok(self._http.post(
            f"{API}/pages", headers=self._headers(),
            json={"parent": {"page_id": self._parent},
                  "properties": {"title": {"title": _text(title)}},
                  "children": children[:BLOCKS_PER_REQUEST]},
            timeout=TIMEOUT,
        ), "page create")
        if not page:
            return None
        for start in range(BLOCKS_PER_REQUEST, len(children), BLOCKS_PER_REQUEST):
            if not self._append(page["id"], children[start:start + BLOCKS_PER_REQUEST]):
                # The page exists and holds the full PDF: keep it rather than create a second one.
                logger.error("Notion page %s is missing its text from block %d on", page["id"], start)
                break
        return page["id"]

    def _append(self, page_id: str, children: List[Dict[str, Any]]) -> bool:
        try:
            response = self._http.patch(
                f"{API}/blocks/{page_id}/children", headers=self._headers(), json={"children": children},
                timeout=TIMEOUT,
            )
        except Exception as exc:
            logger.error("Notion append failed: %s", type(exc).__name__)
            return False
        return self._ok(response, "append") is not None
