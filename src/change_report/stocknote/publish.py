# -*- coding: utf-8 -*-
"""Make the note files and deliver each channel at most once per report id.

Ledger (in run state, key ``stocknote``)::

    {report_id: {"lock": hash, "pdf": "notes/<title without dot> <date>.pdf" | "", "telegram": sent_at | "",
                 "notion": page_id | "", "notion_tries": n, "created": iso}}

Telegram is tried once per run: if the PDF cannot go, the plain text report
goes instead, so a PDF is never sent later on top of it. Notion is retried at
later runs (up to NOTION_MAX_TRIES) because the archive has no time pressure.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .lock import verify_note
from .notion import NotionArchive
from .pdf import html_to_pdf
from .render import render_html
from .seodang import typeset

logger = logging.getLogger(__name__)

NOTES_DIR = "notes"
NOTION_MAX_TRIES = 5
LEDGER_KEEP = 60


@dataclass
class NoteFiles:
    note_path: Path
    html_path: Path
    pdf_path: Optional[Path]
    problems: List[str] = field(default_factory=list)


def ledger(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return state.setdefault("stocknote", {})


def news_titles(data_dir: Path, report_id: str) -> List[str]:
    """Titles of the articles a past note carried; empty when that note is not there."""
    try:
        note = json.loads((Path(data_dir) / "notes" / f"{report_id}.json").read_text(encoding="utf-8"))
        return [str(item["title"]) for item in (note.get("news") or {}).get("items") or []]
    except (OSError, ValueError, KeyError, AttributeError):
        return []


def make_files(note: Dict[str, Any], data_dir: Path, locked_hash: str, pdf: bool = True,
               seodang_script: str = "") -> NoteFiles:
    """Write note.json and HTML, then the PDF. The PDF is skipped if the lock does not match.

    With ``seodang_script`` the PDF uses 서당's layout; if that fails, Merlin's own layout is used.
    """
    folder = Path(data_dir) / NOTES_DIR
    folder.mkdir(parents=True, exist_ok=True)
    rid = note["report_id"]
    note_path, html_path = folder / f"{rid}.json", folder / f"{rid}.html"
    note_path.write_text(json.dumps(note, ensure_ascii=False, indent=1), encoding="utf-8")
    html_text = render_html(note)
    html_path.write_text(html_text, encoding="utf-8")
    files = NoteFiles(note_path, html_path, None)
    if note.get("lock", {}).get("hash") != locked_hash or not verify_note(note):
        files.problems.append("판정 잠금 불일치: 주식노트 PDF를 만들지 않고 글 보고서로 보냄")
        logger.error("Decision lock mismatch for %s; PDF skipped", rid)
        return files
    if pdf and seodang_script:
        page, reason = typeset(Path(seodang_script), note, note_path, folder / f"{rid}.seodang.html")
        if page:
            files.pdf_path = html_to_pdf(page, folder / pdf_name(note))
            reason = "" if files.pdf_path else "서당 조판을 PDF로 바꾸지 못함"
        if reason:
            files.problems.append(f"{reason}: 멀린 기본 양식으로 보냄")
    if pdf and files.pdf_path is None:
        files.pdf_path = html_to_pdf(html_text, folder / pdf_name(note))
        if files.pdf_path is None:
            files.problems.append("PDF를 만들지 못해 글 보고서로 보냄")
    return files


def _title(note: Dict[str, Any]) -> str:
    return note.get("title") or "주식노트"


def pdf_name(note: Dict[str, Any]) -> str:
    """File name the reader sees in Telegram and Notion, e.g. "여의도 수첩 2026-12-10.pdf".

    Telegram drops the middle dot from file names (leaving a double space), so any dot in a title becomes a plain space.
    """
    name = " ".join(_title(note).replace("·", " ").split())
    return f"{name} {note['trade_date']}.pdf"


def caption(note: Dict[str, Any]) -> str:
    verdicts = " · ".join(f"{item['name']} {item['verdict']}" for item in note["summary"]["verdicts"])
    return f"<b>🧙 {_title(note)} {note['trade_date']}({note['weekday']})</b>\n{verdicts}"


def record(state: Dict[str, Any], note: Dict[str, Any], files: NoteFiles, data_dir: Path, now: datetime) -> Dict[str, Any]:
    entry = ledger(state).setdefault(note["report_id"], {
        "lock": note["lock"]["hash"], "pdf": "", "telegram": "", "notion": "", "notion_tries": 0,
        "created": now.isoformat(timespec="seconds"),
    })
    if files.pdf_path is not None:
        entry["pdf"] = str(Path(files.pdf_path).relative_to(Path(data_dir)))
    state["stocknote"] = dict(sorted(ledger(state).items())[-LEDGER_KEEP:])
    return state["stocknote"][note["report_id"]]


def save_to_notion(entry: Dict[str, Any], note: Dict[str, Any], archive: NotionArchive, data_dir: Path) -> Optional[str]:
    """Create the Notion page once. Returns the page id when this call created it."""
    if entry.get("notion") or not archive.configured or entry.get("notion_tries", 0) >= NOTION_MAX_TRIES:
        return None
    entry["notion_tries"] = entry.get("notion_tries", 0) + 1
    pdf_path = Path(data_dir) / entry["pdf"] if entry.get("pdf") else None
    page_id = archive.save(note, pdf_path)
    if page_id:
        entry["notion"] = page_id
    return page_id


def retry_notion(state: Dict[str, Any], archive: NotionArchive, data_dir: Path) -> List[str]:
    """Earlier notes that are not in Notion yet. Returns notes for the header."""
    notes: List[str] = []
    if not archive.configured:
        return notes
    for rid, entry in sorted(ledger(state).items()):
        if entry.get("notion") or entry.get("notion_tries", 0) >= NOTION_MAX_TRIES:
            continue
        path = Path(data_dir) / NOTES_DIR / f"{rid}.json"
        if not path.exists():
            continue
        note = json.loads(path.read_text(encoding="utf-8"))
        if save_to_notion(entry, note, archive, data_dir):
            notes.append(f"노션에 늦게 저장함: {rid}")
    return notes
