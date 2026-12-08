#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone runner for the daily YouTube stock-broadcast analysis.

Examples:
    python scripts/youtube_broadcast_digest.py             # analyse today's videos, print + save digest
    python scripts/youtube_broadcast_digest.py --dry-run   # only list which videos would be analysed
    python scripts/youtube_broadcast_digest.py --notify    # also push the digest via configured channels
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.config import setup_env  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily YouTube stock-broadcast analysis (Gemini)")
    parser.add_argument("--dry-run", action="store_true", help="List planned videos without calling Gemini")
    parser.add_argument("--force", action="store_true", help="Retry videos that failed earlier today")
    parser.add_argument("--notify", action="store_true", help="Send the digest through configured notification channels")
    args = parser.parse_args()

    setup_env()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    from src.services.youtube_broadcast_service import YouTubeBroadcastSettings, YouTubeBroadcastService

    settings = YouTubeBroadcastSettings.from_env()
    if not settings.channels:
        print("YOUTUBE_CHANNELS 가 비어 있습니다. .env 에 분석할 채널을 넣어 주세요.")
        return 1
    if not args.dry_run and not settings.gemini_api_key:
        print("GEMINI_API_KEY 가 없습니다. .env 또는 GitHub Secrets 에 넣어 주세요.")
        return 1
    if not args.dry_run and not settings.enabled:
        print("참고: YOUTUBE_ANALYSIS_ENABLED=false 이지만 단독 실행이므로 그대로 진행합니다.")
        settings.enabled = True

    service = YouTubeBroadcastService(settings=settings)
    cache = service.collect_today(force=args.force, dry_run=args.dry_run)

    if args.dry_run:
        for rec in cache.get("videos", {}).values():
            print(f"[{rec.get('status')}] {rec.get('channel')} | {rec.get('title')} | {rec.get('url')}")
        return 0

    digest = service.build_daily_digest(cache)
    print(digest)
    out_path = Path(settings.cache_dir) / f"{cache.get('date')}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(digest, encoding="utf-8")
    print(f"저장됨: {out_path}")

    if args.notify:
        from src.notification import NotificationService

        notifier = NotificationService()
        if notifier.is_available():
            notifier.send(digest)
        else:
            print("알림 채널이 설정되어 있지 않아 전송을 건너뜁니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
