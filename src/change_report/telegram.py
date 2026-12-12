# -*- coding: utf-8 -*-
"""Telegram delivery to the owner's chat only (TELEGRAM_CHAT_ID)."""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Callable, List, Optional

import requests

logger = logging.getLogger(__name__)

API_URL = "https://api.telegram.org/bot{token}/sendMessage"
DOC_URL = "https://api.telegram.org/bot{token}/sendDocument"
CAPTION_CHARS = 1000  # Telegram caption limit is 1024
MAX_CHARS = 4000  # Telegram limit is 4096; keep headroom
TIMEOUT = 20
RETRY_WAITS = (2.0, 6.0)  # seconds between the three attempts for one message


def split_message(text: str, limit: int = MAX_CHARS) -> List[str]:
    """Split on line breaks so HTML tags (kept on single lines) never break."""
    chunks: List[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


class TelegramSender:
    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        http_post: Optional[Callable[..., Any]] = None,
        sleep: Optional[Callable[[float], None]] = None,
    ):
        self._token = bot_token
        self._chat_id = chat_id
        self._post = http_post or requests.post
        self._sleep = sleep or time.sleep

    @property
    def configured(self) -> bool:
        return bool(self._token and self._chat_id)

    def send(self, messages: List[str]) -> bool:
        """Send HTML messages in order. Returns True only if all were accepted."""
        return not self.send_pending(messages)

    def send_pending(self, messages: List[str]) -> List[str]:
        """Send in order and return what is still unsent (empty list = all delivered).

        Stops at the first message that fails after its retries, so a later
        resend continues from there and the order is kept.
        """
        chunks = [chunk for message in messages for chunk in split_message(message)]
        if not self.configured:
            logger.warning("Telegram is not configured; report not sent")
            return chunks
        for index, chunk in enumerate(chunks):
            if not self._send_one(chunk):
                return chunks[index:]
        return []

    def send_document(self, path: str, caption: str = "") -> bool:
        """Send one file (the PDF note) with an HTML caption. Same retry rules as messages."""
        if not self.configured:
            logger.warning("Telegram is not configured; document not sent")
            return False
        data = {"chat_id": self._chat_id, "caption": caption[:CAPTION_CHARS], "parse_mode": "HTML"}

        def post() -> Any:
            with open(path, "rb") as handle:
                return self._post(
                    DOC_URL.format(token=self._token), data=data,
                    files={"document": (os.path.basename(path), handle, "application/pdf")}, timeout=TIMEOUT * 3,
                )

        return self._with_retries(post)

    def _send_one(self, text: str) -> bool:
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        return self._with_retries(
            lambda: self._post(API_URL.format(token=self._token), json=payload, timeout=TIMEOUT)
        )

    def _with_retries(self, post: Callable[[], Any]) -> bool:
        for attempt in range(len(RETRY_WAITS) + 1):
            wait = RETRY_WAITS[attempt] if attempt < len(RETRY_WAITS) else None
            try:
                response = post()
                if response.status_code == 200 and response.json().get("ok"):
                    return True
                # Never log the URL: it contains the bot token.
                logger.error("Telegram rejected a message: HTTP %s", response.status_code)
                if response.status_code == 429 and wait is not None:
                    try:
                        wait = max(wait, float(response.json().get("parameters", {}).get("retry_after", 0)))
                    except (ValueError, TypeError, AttributeError):
                        pass
                elif 400 <= response.status_code < 500:
                    return False  # a malformed message will not get better by retrying
            except Exception as exc:
                logger.error("Telegram send failed: %s", type(exc).__name__)
            if wait is None:
                break
            self._sleep(min(wait, 60.0))
        return False
