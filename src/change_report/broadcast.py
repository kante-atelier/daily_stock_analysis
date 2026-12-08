# -*- coding: utf-8 -*-
"""Attach point for broadcast opinions (YouTube feature, fork PR #1).

Called only after the verdict is fixed and logged, so broadcast opinions can
never influence it. Until PR #1 is merged the service module does not exist
and this returns nothing.
"""

from __future__ import annotations

import logging
from typing import Optional

from .models import Security

logger = logging.getLogger(__name__)


def broadcast_reference(security: Security) -> Optional[str]:
    try:
        from src.services.youtube_broadcast_service import get_youtube_broadcast_service
    except ImportError:
        return None
    try:
        service = get_youtube_broadcast_service()
        if not service.is_available():
            return None
        return service.get_context_for_stock(security.code, security.name) or None
    except Exception as exc:  # reference material only: never fail the report
        logger.warning("Broadcast reference failed (ignored): %s", type(exc).__name__)
        return None
