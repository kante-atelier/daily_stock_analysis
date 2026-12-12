# -*- coding: utf-8 -*-
"""Decision lock: once verdicts are logged, their hash is fixed.

Editing and publishing may add explanations, charts and broadcast notes, but a
note whose verdicts no longer match the lock is never published.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List

LOCKED_FIELDS = ("security", "verdict", "confidence", "outlook_5d", "outlook_20d", "issue_id")


def lock_rows(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    picked = [{name: str(row.get(name, "") or "") for name in LOCKED_FIELDS} for row in rows]
    return sorted(picked, key=lambda row: row["security"])


def lock_hash(report_id: str, rows: Iterable[Dict[str, Any]]) -> str:
    body = {"report_id": report_id, "verdicts": lock_rows(rows)}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_note(note: Dict[str, Any]) -> bool:
    lock = note.get("lock") or {}
    expected = lock.get("hash")
    return bool(expected) and lock_hash(note.get("report_id", ""), note.get("stocks", [])) == expected
