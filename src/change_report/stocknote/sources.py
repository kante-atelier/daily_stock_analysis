# -*- coding: utf-8 -*-
"""Source registry: which upstreams may appear in the note (허용/금지/미확인)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

ALLOWED = "허용"
BANNED = "금지"
UNKNOWN = "미확인"
REGISTRY_PATH = Path(__file__).with_name("source_registry.json")


def load_registry(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    data = json.loads(Path(path or REGISTRY_PATH).read_text(encoding="utf-8"))
    return dict(data.get("sources", {}))


def status_of(source: str, registry: Dict[str, Dict[str, Any]]) -> str:
    """Status for a source name. Anything not listed is 미확인."""
    entry = registry.get(source)
    status = str(entry.get("status", UNKNOWN)) if entry else UNKNOWN
    return status if status in (ALLOWED, BANNED, UNKNOWN) else UNKNOWN


def is_allowed(source: str, registry: Dict[str, Dict[str, Any]]) -> bool:
    """Only 허용 passes; 미확인 is blocked until someone checks the terms."""
    return status_of(source, registry) == ALLOWED
