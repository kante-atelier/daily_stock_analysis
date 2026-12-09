# -*- coding: utf-8 -*-
"""HTML -> PDF with a headless browser (Playwright + Chromium).

Playwright is optional: without it the note is not made and the run falls back
to the plain Telegram text report.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def html_to_pdf(html_text: str, out_path: Path, timeout_ms: int = 60000) -> Optional[Path]:
    """Write a PDF and return its path, or None when it could not be made."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.warning("Playwright is not installed; PDF note skipped")
        return None
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp.pdf")
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception:
                # No downloaded Chromium: use the Chrome that is already installed.
                browser = playwright.chromium.launch(channel="chrome")
            try:
                page = browser.new_page()
                page.set_content(html_text, wait_until="load", timeout=timeout_ms)
                # Page size comes from the CSS @page rule.
                page.pdf(path=str(tmp), print_background=True, prefer_css_page_size=True)
            finally:
                browser.close()
    except Exception as exc:  # browser missing, render crash, timeout
        logger.error("PDF rendering failed: %s", type(exc).__name__)
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(out_path)
    return out_path
