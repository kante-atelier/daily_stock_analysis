# -*- coding: utf-8 -*-
"""Ask 서당 (the owner's publishing desk, a separate folder on the Mac) to lay out the note.

서당 owns the design only: note.json goes in, HTML comes out. It runs as its own
process with a time limit, and the result is used only if it carries this
note's verdicts and lock. On any problem the caller keeps Merlin's own layout,
so a design change can never stop the evening report.
"""

from __future__ import annotations

import html
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 60


def _missing(page: str, note: Dict[str, Any]) -> str:
    """The first thing a complete page must show but does not."""
    wanted = [note["trade_date"], note["lock"]["hash"][:16], note["disclaimer"]]
    for stock in note["stocks"]:
        wanted += [stock["name"], stock["verdict"]]
        if not note.get("digest"):  # the short edition lists only the numbers it shows
            wanted += [card["value"] for card in stock["cards"]]
    for text in wanted:
        if html.escape(str(text), quote=False) not in page:
            return str(text)
    return "" if page.rstrip().endswith("</html>") else "</html>"


def typeset(script: Path, note: Dict[str, Any], note_path: Path, out_path: Path,
            timeout: int = TIMEOUT_SECONDS) -> Tuple[str, str]:
    """Returns (html, "") or ("", reason in Korean)."""
    script, out_path = Path(script).expanduser(), Path(out_path)
    if not script.is_file():
        return "", "서당 조판 파일이 없음"
    try:
        out_path.unlink(missing_ok=True)  # never pick up an earlier run's page
        done = subprocess.run([sys.executable, str(script), "--note", str(Path(note_path).resolve()), "--out", str(out_path.resolve())],
                              capture_output=True, text=True, timeout=timeout, cwd=str(script.parent))
        if done.returncode != 0:
            logger.error("서당 layout failed: %s", done.stderr.strip()[-500:])
            return "", "서당 조판 오류"
        page = out_path.read_text(encoding="utf-8")
    except subprocess.TimeoutExpired:
        return "", "서당 조판 시간 초과"
    except (OSError, UnicodeDecodeError) as exc:
        logger.error("서당 layout failed: %s", type(exc).__name__)
        return "", "서당 조판 결과를 읽지 못함"
    gap = _missing(page, note)
    if gap:
        logger.error("서당 layout left out: %s", gap)
        return "", "서당 조판에 빠진 내용이 있음"
    return page, ""
